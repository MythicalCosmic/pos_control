"""Releases board, channels, public update manifests and shared downloads."""
import hashlib
import io
import json

import pytest
from django.core import signing
from django.test import Client
from django.utils import timezone

from licenses.models import ControlEvent, HeartbeatEvent, LicenseKey
from releases.models import Channel, Download, Release
from releases.services import SHARE_SALT
from tenants.models import Tenant


pytestmark = pytest.mark.django_db


def upload_release(vendor, version='1.0.27', product='till', body=b'MZ setup'):
    file = io.BytesIO(body * 100)
    file.name = f'AlphaPOS-Setup-{version}.exe'
    return vendor.upload('/releases', {'product': product, 'version': version,
                                       'notes': 'Brand packs', 'file': file})


class TestReleases:
    def test_upload_promote_and_public_manifest(self, vendor, files_root):
        response = upload_release(vendor)
        assert response.status_code == 201, response.content
        release = response.json()['data']
        assert release['artifact']['sha256'] == hashlib.sha256(b'MZ setup' * 100).hexdigest()
        assert upload_release(vendor).json()['code'] == 'release_conflict'
        channel = vendor.post('/channels', {'product': 'till', 'name': 'stable'}).json()['data']
        assert channel['manifest_url'] == 'http://testserver/api/v1/updates/till/stable/manifest.json'
        assert Client().get('/api/v1/updates/till/stable/manifest.json').status_code == 404
        promoted = vendor.post(f"/channels/{channel['id']}/promote", {'release_id': release['id']})
        assert promoted.status_code == 200
        assert promoted.json()['data']['release']['version'] == '1.0.27'
        manifest = Client().get('/api/v1/updates/till/stable/manifest.json').json()
        assert manifest['version'] == '1.0.27' and manifest['notes'] == 'Brand packs'
        assert manifest['sha256'] == release['artifact']['sha256']
        path = manifest['url'].replace('http://testserver', '')
        file = Client().get(path)
        assert file.status_code == 200
        assert hashlib.sha256(b''.join(file.streaming_content)).hexdigest() == manifest['sha256']
        assert ControlEvent.objects.filter(action='CHANNEL_PROMOTE').count() == 1

    def test_only_the_promoted_version_is_public(self, vendor, files_root):
        old = upload_release(vendor, '1.0.26').json()['data']
        new = upload_release(vendor, '1.0.27').json()['data']
        channel = vendor.post('/channels', {'product': 'till', 'name': 'stable'}).json()['data']
        vendor.post(f"/channels/{channel['id']}/promote", {'release_id': new['id']})
        assert Client().get(f"/api/v1/updates/till/stable/{old['id']}/AlphaPOS-Setup-1.0.26.exe"
                            ).status_code == 404

    def test_promote_needs_a_file_and_permission(self, vendor, reader, files_root):
        bare = vendor.post('/releases', {'product': 'till', 'version': '1.0.25'}).json()['data']
        channel = vendor.post('/channels', {'product': 'till', 'name': 'shehir'}).json()['data']
        assert vendor.post(f"/channels/{channel['id']}/promote",
                           {'release_id': bare['id']}).json()['code'] == 'release_missing_file'
        assert reader.post(f"/channels/{channel['id']}/promote", {'release_id': bare['id']}
                           ).status_code == 403
        assert vendor.post('/releases', {'product': 'till', 'version': 'latest!'}).status_code == 422

    def test_register_a_server_file(self, vendor, files_root, tmp_path, settings):
        incoming = tmp_path / 'incoming'
        incoming.mkdir()
        (incoming / 'AlphaPOS-1.0.51-Setup.exe').write_bytes(b'MZ engine')
        settings.RELEASES_IMPORT_DIR = str(incoming)
        response = vendor.post('/releases', {'product': 'engine', 'version': '1.0.51',
                                             'server_path': 'AlphaPOS-1.0.51-Setup.exe'})
        assert response.status_code == 201, response.content
        assert response.json()['data']['source'] == 'server_file'
        assert vendor.post('/releases', {'product': 'engine', 'version': '1.0.52',
                                         'server_path': '../../etc/passwd'}).status_code == 422

    def test_board_shows_who_runs_what(self, vendor):
        tenant = Tenant.objects.create(org_name='Sultan Tandir', email='s@alpha.local',
                                       update_channel='sultan')
        key, _ = LicenseKey.issue(tenant)
        HeartbeatEvent.objects.create(license_key=key, client_version='1.0.50',
                                      payload={'till_version': '1.0.26'})
        Channel.objects.create(product='till', name='sultan')
        board = vendor.get('/releases').json()['data']
        row = [r for r in board['installed'] if r['tenant']['id'] == tenant.pk][0]
        assert row == {'tenant': row['tenant'], 'channel': 'sultan', 'till_versions': ['1.0.26'],
                       'engine_versions': ['1.0.50'], 'tills': 1}
        assert board['products']['till']['channels'][0]['tenants'][0]['id'] == tenant.pk

    def test_import_downloads_manifest_drops_local_paths(self, vendor):
        manifest = {'title': 'Alpha POS downloads', 'groups': [
            {'id': 'sultan', 'name': 'Sultan Tandir', 'place': 'İstanbul',
             'items': [{'kind': 'till', 'version': '1.0.26', 'src': '~/Desktop/x.exe',
                        'older': [{'version': '1.0.25', 'src': '~/y.exe'}]},
                       {'kind': 'server', 'version': '1.0.50', 'src': '~/z.exe'}]}]}
        data = vendor.post('/releases/import-manifest', manifest).json()['data']
        assert data['groups'][0]['till'] == '1.0.26' and data['groups'][0]['server'] == '1.0.50'
        assert '~/' not in json.dumps(data)
        assert vendor.get('/releases').json()['data']['sources']['downloads_manifest']['groups']
        assert vendor.post('/releases/import-manifest', {'title': 'x'}).status_code == 422

    def test_scan_update_repo(self, vendor, tmp_path, settings):
        settings.UPDATE_REPO_DIR = ''
        assert vendor.post('/releases/scan-update-repo').status_code == 409
        repo = tmp_path / 'repo' / 'metadata'
        repo.mkdir(parents=True)
        (repo / 'targets.json').write_text(json.dumps({'signed': {'targets': {
            'AlphaPOS-1.0.49.tar.gz': {}, 'AlphaPOS-1.0.50.tar.gz': {}, 'AlphaPOS-1.0.50.patch': {}}}}))
        settings.UPDATE_REPO_DIR = str(tmp_path / 'repo')
        data = vendor.post('/releases/scan-update-repo').json()['data']
        assert data['versions'] == ['1.0.50', '1.0.49']


class TestSharedDownloads:
    def _download(self, files_root):
        path = files_root / 'downloads' / 'x.exe'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'MZ branded')
        return Download.objects.create(kind='branded_installer', label='x', filename='x.exe',
                                       path='downloads/x.exe', size=10,
                                       sha256=hashlib.sha256(b'MZ branded').hexdigest())

    def test_share_link_works_without_login_until_it_expires(self, vendor, files_root):
        download = self._download(files_root)
        share = vendor.post(f'/downloads/{download.pk}/share', {'hours': 2}).json()['data']
        path = share['url'].replace('http://testserver', '')
        response = Client().get(path)
        assert response.status_code == 200
        assert b''.join(response.streaming_content) == b'MZ branded'
        assert response['X-Content-SHA256'] == download.sha256
        # The expiry is inside the signature: changing it breaks the link.
        value = path.rsplit('/', 1)[-1]
        data = signing.loads(value, salt=SHARE_SALT)
        data['e'] = int(timezone.now().timestamp()) + 10 ** 6
        forged = signing.dumps(data, salt='wrong-salt')
        assert Client().get(f'/api/v1/downloads/{forged}').status_code == 404
        expired = signing.dumps({'d': download.pk, 's': download.sha256[:16],
                                 'e': int(timezone.now().timestamp()) - 1}, salt=SHARE_SALT)
        assert Client().get(f'/api/v1/downloads/{expired}').status_code == 410
        assert ControlEvent.objects.filter(action='DOWNLOAD_SHARE').count() == 1

    def test_download_requires_vendor_login(self, files_root):
        download = self._download(files_root)
        assert Client().get(f'/api/admin/downloads/{download.pk}/file').status_code == 401


class TestReleaseModel:
    def test_has_file(self):
        assert Release(path='').has_file is False
        assert Release(path='releases/x').has_file is True
