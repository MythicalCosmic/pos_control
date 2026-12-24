"""Brand packs: the packer library/CLI and the Brand Studio API."""
import hashlib
import io
import json
import zipfile

import pytest
from PIL import Image

from brands import packer
from brands.models import BrandAsset, BrandPack
from licenses.models import ControlEvent
from releases.models import Download, Release
from tenants.models import Tenant


def logo(size=(800, 600), color=(139, 30, 45), accent=(212, 162, 76), alpha=True):
    mode = 'RGBA' if alpha else 'RGB'
    image = Image.new(mode, size, (0, 0, 0, 0) if alpha else (255, 255, 255))
    w, h = size
    for x in range(w // 8, w * 7 // 8):
        for y in range(h // 8, h * 7 // 8):
            inner = abs(x - w // 2) < w // 6 and abs(y - h // 2) < h // 6
            image.putpixel((x, y), (*(accent if inner else color), 255)[:len(mode)])
    buf = io.BytesIO()
    image.save(buf, format='PNG')
    return buf.getvalue()


def pack_files(**brand_overrides):
    brand = packer.default_brand('sultan-tandir', 'Sultan Tandir', 'TR')
    brand.update(brand_overrides)
    files = {'brand.json': packer.brand_json_bytes(brand), 'mark.png': packer.prepare_mark(logo())}
    return packer.complete_files(files)[0]


def fake_setup(tmp_path, name='AlphaPOS-Setup-1.0.27.exe', body=b'PE body' * 1000):
    path = tmp_path / name
    path.write_bytes(b'MZ' + body)
    return path


class TestColours:
    def test_wcag_like_the_till(self):
        assert packer.contrast('#FFFFFF', '#000000') == pytest.approx(21.0)
        assert packer.contrast('#FFFFFF', '#FFFFFF') == pytest.approx(1.0)
        assert packer.contrast('#FFFFFF', '#1BA36D') == pytest.approx(3.23, abs=0.01)

    def test_defaults_pick_readable_text(self):
        assert packer.default_on_primary('#8B1E2D') == '#FFFFFF'
        assert packer.default_on_primary('#F7D046') == '#111111'
        assert packer.contrast(packer.readable_primary('#7FD3A8'), '#FFFFFF') >= 4.5

    def test_suggestions_from_a_logo(self):
        result = packer.suggest_colors(logo())
        assert result['width'] == 800 and result['square'] is False and result['has_alpha'] is True
        first = result['suggestions'][0]
        assert packer.contrast(first['on_primary'], first['primary']) >= 4.5
        assert any('not square' in w for w in result['warnings'])
        assert result['dominant'][0]['share'] > 0.3


class TestImages:
    def test_receipt_logo_is_1bit_576_wide(self):
        data = packer.make_receipt_logo(logo())
        image = Image.open(io.BytesIO(data))
        assert image.mode == '1' and image.width == 576 and image.height <= 400
        assert not packer.validate_image('receipt.png', data)[0]
        # Dithered: black and white both present.
        assert {0, 255} <= set(image.convert('L').getdata())

    def test_ico_has_every_size(self):
        icon = Image.open(io.BytesIO(packer.make_ico(packer.prepare_mark(logo()))))
        assert icon.format == 'ICO'
        assert {(16, 16), (32, 32), (48, 48), (256, 256)} <= set(icon.info['sizes'])

    def test_prepare_mark_makes_it_square_and_transparent(self):
        mark = Image.open(io.BytesIO(packer.prepare_mark(logo((900, 300)))))
        assert mark.size == (1024, 1024) and mark.mode == 'RGBA'
        assert mark.getpixel((0, 0))[3] == 0

    def test_image_rules(self):
        small = logo((300, 300))
        errors, _, _ = packer.validate_image('mark.png', small)
        assert any('at least 512' in e for e in errors)
        errors, _, _ = packer.validate_image('receipt.png', logo((576, 200)))
        assert any('1-bit' in e for e in errors)
        errors, _, _ = packer.validate_image('mark.png', b'not an image')
        assert errors


class TestBrandJson:
    def test_defaults_and_unknown_keys(self):
        brand = packer.normalize_brand({'name': 'Kafe', 'colors': {'primary': '#2A6F4E'},
                                        'future_key': {'x': 1}}, pack_id='kafe', version=2)
        assert brand['id'] == 'kafe' and brand['version'] == 2 and brand['future_key'] == {'x': 1}
        assert brand['colors']['on_primary'] == '#FFFFFF'
        assert brand['colors']['paper'] == packer.DEFAULT_PAPER
        assert brand['region']['currency']['code'] == 'UZS'
        assert packer.validate_brand(brand) == ([], [])

    def test_turkey_preset(self):
        brand = packer.default_brand('sultan-tandir', 'Sultan Tandir', 'TR')
        assert brand['region']['utc_offset_minutes'] == 180
        assert brand['region']['currency'] == {'code': 'TRY', 'symbol': 'TL', 'decimals': 2,
                                               'symbol_after': True}
        assert brand['payments']['mode'] == 'fixed'
        assert brand['receipt']['thanks'] == 'TEŞEKKÜR EDERİZ!'

    def test_rules(self):
        brand = packer.default_brand('x', 'X')
        brand.update({'schema': 2, 'id': 'Bad Id', 'look': 'neon'})
        brand['colors']['primary'] = 'red'
        brand['region']['currency']['decimals'] = 3
        brand['payments'] = {'mode': 'fixed', 'methods': [{'code': 'BITCOIN', 'label': 'B'}]}
        brand['updates'] = {'manifest_url': 'http://insecure'}
        brand['installer']['shortcut_name'] = 'a/b'
        errors, _ = packer.validate_brand(brand)
        text = ' '.join(errors)
        for fragment in ('schema', 'id must', 'colors.primary', 'look', 'decimals', 'BITCOIN'
                         .replace('BITCOIN', 'payments.methods[0]'), 'manifest_url', 'shortcut_name'):
            assert fragment in text

    def test_low_contrast_is_a_warning(self):
        brand = packer.default_brand('cafe', 'Cafe')
        brand['colors'].update({'primary': '#F7D046', 'on_primary': '#FFFFFF'})
        errors, warnings = packer.validate_brand(brand)
        assert not errors and any('4.5:1' in w for w in warnings)


class TestPackAndOverlay:
    def test_export_is_deterministic_and_validates(self, tmp_path):
        files = pack_files()
        first, second = packer.export_alphabrand(files), packer.export_alphabrand(files)
        assert first == second
        report = packer.validate_pack(packer.read_pack_bytes(first))
        assert report.ok, report.errors
        assert set(packer.read_pack_bytes(first)) == {'brand.json', 'mark.png', 'receipt.png', 'app.ico'}

    def test_pack_over_8_mib_is_refused(self):
        files = pack_files()
        files['splash.png'] = b'x' * (8 * 1024 * 1024)
        assert not packer.validate_files(files).ok

    def test_installer_overlay_round_trip_and_replace(self, tmp_path):
        setup = fake_setup(tmp_path)
        engine = tmp_path / 'AlphaPOS-Server-Setup.exe'
        engine.write_bytes(b'MZ engine' * 100)
        out = tmp_path / 'out' / 'Branded.exe'
        size, digest = packer.build_installer(
            setup, out, brand_files=pack_files(), engine_setup=engine,
            install_json={'install_code': 'K7QD-2MHX-9TPA', 'role': 'main'},
        )
        data = out.read_bytes()
        assert size == len(data) and digest == hashlib.sha256(data).hexdigest()
        assert data.startswith(setup.read_bytes())
        magic, offset, length = packer.FOOTER.unpack(data[-32:])
        assert magic == b'ALPHAPOS-OVERLAY' and offset == setup.stat().st_size
        assert offset + length + 32 == len(data)
        with zipfile.ZipFile(io.BytesIO(packer.read_overlay(out))) as archive:
            names = set(archive.namelist())
            assert {'brand/brand.json', 'brand/mark.png', 'engine/AlphaPOS-Server-Setup.exe',
                    'install.json'} <= names
            assert json.loads(archive.read('install.json'))['install_code'] == 'K7QD-2MHX-9TPA'
            assert archive.read('engine/AlphaPOS-Server-Setup.exe') == engine.read_bytes()
        # Re-branding a branded installer replaces the overlay instead of nesting it.
        again = tmp_path / 'again.exe'
        packer.build_installer(out, again, install_json={'role': 'terminal'})
        assert again.read_bytes().startswith(setup.read_bytes())
        with zipfile.ZipFile(io.BytesIO(packer.read_overlay(again))) as archive:
            assert archive.namelist() == ['install.json']

    def test_no_overlay_and_not_a_program(self, tmp_path):
        assert packer.read_overlay(fake_setup(tmp_path)) is None
        bad = tmp_path / 'bad.exe'
        bad.write_bytes(b'not a PE file')
        with pytest.raises(packer.PackError):
            packer.build_installer(bad, tmp_path / 'x.exe')

    def test_cli(self, tmp_path, capsys):
        folder = tmp_path / 'pack'
        folder.mkdir()
        for name, data in pack_files().items():
            if name in ('brand.json', 'mark.png'):
                (folder / name).write_bytes(data)
        out = tmp_path / 'sultan.alphabrand'
        assert packer.main(['export', str(folder), '-o', str(out)]) == 0
        assert 'generated receipt.png, app.ico' in capsys.readouterr().out
        assert packer.main(['validate', str(out)]) == 0
        receipt = tmp_path / 'r.png'
        assert packer.main(['receipt', str(folder / 'mark.png'), '-o', str(receipt)]) == 0
        assert Image.open(receipt).width == 576
        setup = fake_setup(tmp_path)
        branded = tmp_path / 'branded.exe'
        assert packer.main(['installer', '--setup', str(setup), '--pack', str(out),
                            '--install-code', 'K7QD-2MHX-9TPA', '--role', 'main',
                            '-o', str(branded)]) == 0
        capsys.readouterr()
        assert packer.main(['inspect', str(branded)]) == 0
        assert 'brand/brand.json' in capsys.readouterr().out
        (folder / 'brand.json').write_text('{"schema": 9}')
        assert packer.main(['validate', str(folder)]) == 1


@pytest.mark.django_db
class TestBrandStudioApi:
    @pytest.fixture
    def tenant(self):
        return Tenant.objects.create(org_name='Sultan Tandir', email='sultantandir@alpha.local',
                                     slug='sultan-tandir', country='TR')

    def _new_pack(self, vendor, tenant):
        response = vendor.post('/brands', {'tenant_id': tenant.pk})
        assert response.status_code == 201, response.content
        return response.json()['data']

    def _save(self, vendor, pack_id, brand, **files):
        payload = {'brand': json.dumps(brand)}
        for field, data in files.items():
            payload[field] = io.BytesIO(data)
            payload[field].name = f'{field}.png'
        return vendor.upload(f'/brands/{pack_id}/versions', payload)

    def test_full_flow(self, vendor, tenant):
        pack = self._new_pack(vendor, tenant)
        assert pack['pack_id'] == 'sultan-tandir' and pack['latest_version'] is None
        assert vendor.post('/brands', {'tenant_id': tenant.pk}).status_code == 409
        brand = packer.default_brand('ignored', 'Sultan Tandir', 'TR')
        brand['colors'] = {'primary': '#8B1E2D', 'accent': '#D4A24C', 'paper': '#FBF7F2'}
        response = self._save(vendor, 'sultan-tandir', brand, mark=logo((900, 700), alpha=False))
        assert response.status_code == 201, response.content
        version = response.json()['data']
        assert version['version'] == 1 and version['brand']['id'] == 'sultan-tandir'
        assert version['brand']['colors']['on_primary'] == '#FFFFFF'
        assets = {a['name']: a for a in version['assets']}
        assert assets['receipt.png']['generated'] and assets['app.ico']['generated']
        assert assets['mark.png']['width'] == 1024  # made square
        assert version['validation']['ok'] is True

        # A second version keeps the uploaded mark, regenerates the rest.
        brand['name'] = 'Sultan Tandir Fırın'
        second = self._save(vendor, 'sultan-tandir', brand).json()['data']
        assert second['version'] == 2
        assert BrandAsset.objects.filter(version__version=2, name='mark.png').exists()
        assert vendor.post('/brands/sultan-tandir/publish', {'version': 1}).json()['data'][
            'published_version'] == 1
        detail = vendor.get('/brands/sultan-tandir').json()['data']
        assert [v['version'] for v in detail['versions']] == [2, 1]
        assert detail['versions'][1]['published'] is True

        asset = vendor.get('/brands/sultan-tandir/versions/1/assets/receipt.png')
        assert asset.status_code == 200 and asset['Content-Type'] == 'image/png'
        archive = vendor.get('/brands/sultan-tandir/versions/1/archive')
        assert archive['Content-Type'] == 'application/zip'
        assert packer.validate_pack(packer.read_pack_bytes(archive.content)).ok
        assert ControlEvent.objects.filter(action='BRAND_VERSION_CREATE').count() == 2
        assert ControlEvent.objects.filter(action='BRAND_PUBLISH').count() == 1

    def test_invalid_pack_is_422_with_reasons(self, vendor, tenant):
        self._new_pack(vendor, tenant)
        brand = packer.default_brand('x', 'Sultan Tandir', 'TR')
        brand['colors']['primary'] = 'brown'
        response = self._save(vendor, 'sultan-tandir', brand, mark=logo())
        assert response.status_code == 422
        assert any('colors.primary' in e for e in response.json()['errors']['validation'])
        missing_mark = self._save(vendor, 'sultan-tandir', packer.default_brand('x', 'X'))
        assert missing_mark.status_code == 422

    def test_analyze_logo_and_presets(self, vendor):
        upload = io.BytesIO(logo())
        upload.name = 'logo.png'
        response = vendor.upload('/brands/analyze-logo', {'file': upload})
        assert response.status_code == 200
        assert len(response.json()['data']['suggestions']) == 3
        presets = vendor.get('/brands/presets').json()['data']
        assert set(presets['regions']) == {'UZ', 'TR'}
        assert presets['regions']['TR']['currency']['code'] == 'TRY'

    def test_branded_installer_lands_in_downloads(self, vendor, tenant, files_root, tmp_path):
        self._new_pack(vendor, tenant)
        self._save(vendor, 'sultan-tandir', packer.default_brand('x', 'Sultan Tandir', 'TR'),
                   mark=logo())
        setup = files_root / 'releases' / 'till' / '1.0.27' / 'AlphaPOS-Setup-1.0.27.exe'
        setup.parent.mkdir(parents=True)
        setup.write_bytes(b'MZ till setup' * 1000)
        release = Release.objects.create(product='till', version='1.0.27',
                                         path='releases/till/1.0.27/AlphaPOS-Setup-1.0.27.exe',
                                         filename='AlphaPOS-Setup-1.0.27.exe')
        empty = Release.objects.create(product='till', version='1.0.26')
        assert vendor.post('/brands/sultan-tandir/versions/1/installer',
                           {'release_id': empty.pk}).json()['code'] == 'release_missing_file'
        response = vendor.post('/brands/sultan-tandir/versions/1/installer',
                               {'release_id': release.pk, 'role': 'terminal'})
        assert response.status_code == 201, response.content
        data = response.json()['data']
        assert data['filename'] == 'SultanTandirPOS-Setup-1.0.27-terminal.exe'
        assert data['tenant']['id'] == tenant.pk and data['kind'] == 'branded_installer'
        download = Download.objects.get()
        built = files_root / download.path
        assert hashlib.sha256(built.read_bytes()).hexdigest() == data['sha256']
        assert packer.read_overlay(built) is not None
        file_response = vendor.get(f"/downloads/{data['id']}/file")
        assert file_response.status_code == 200
        assert b''.join(file_response.streaming_content) == built.read_bytes()
        restaurant = vendor.get(f'/restaurants/{tenant.pk}').json()['data']
        assert restaurant['downloads'][0]['sha256'] == data['sha256']

    def test_snapshots_report_when_unavailable(self, vendor, tenant, settings):
        settings.TILL_SNAPSHOT_BINARY = ''
        self._new_pack(vendor, tenant)
        self._save(vendor, 'sultan-tandir', packer.default_brand('x', 'Sultan Tandir', 'TR'),
                   mark=logo())
        data = vendor.post('/brands/sultan-tandir/versions/1/snapshots').json()['data']
        assert data['available'] is False and 'TILL_SNAPSHOT_BINARY' in data['reason']

    def test_reader_cannot_save(self, reader, tenant):
        BrandPack.objects.create(pack_id='sultan-tandir', name='Sultan', tenant=tenant)
        assert reader.post('/brands', {'tenant_id': tenant.pk}).status_code == 403
        assert reader.upload('/brands/sultan-tandir/versions', {'brand': '{}'}).status_code == 403
        assert reader.get('/brands').status_code == 200


@pytest.mark.django_db
def test_multipart_save_is_idempotent(vendor):
    tenant = Tenant.objects.create(org_name='Kafe', email='kafe@alpha.local', slug='kafe')
    vendor.post('/brands', {'tenant_id': tenant.pk})
    brand = json.dumps(packer.default_brand('kafe', 'Kafe'))

    def send():
        mark = io.BytesIO(logo())
        mark.name = 'mark.png'
        return vendor.upload('/brands/kafe/versions', {'brand': brand, 'mark': mark}, key='save-1')

    first, second = send(), send()
    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    assert BrandPack.objects.get(pack_id='kafe').versions.count() == 1
    other = io.BytesIO(logo(color=(10, 80, 160)))
    other.name = 'mark.png'
    conflict = vendor.upload('/brands/kafe/versions', {'brand': brand, 'mark': other}, key='save-1')
    assert conflict.status_code == 409 and conflict.json()['code'] == 'idempotency_conflict'
