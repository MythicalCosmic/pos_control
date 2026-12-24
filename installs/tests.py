"""Install codes and the public redeem endpoint (CONTROL_CENTER_V2.md §3)."""
import hashlib
import json
from datetime import timedelta

import pytest
from django.db import connection
from django.test import Client, override_settings
from django.utils import timezone

from billing.models import Subscription
from brands import packer
from brands.models import BrandPack
from brands.services import publish, save_version
from installs.models import ALPHABET, InstallCode, InstallRedemption, generate_code, normalize_code
from licenses.models import ControlEvent, LicenseKey
from servers.models import CloudStack, Server
from tenants.models import Tenant
from vendor_api.secretbox import seal


pytestmark = pytest.mark.django_db

MACHINE = {'hostname': 'KASSA-1', 'fingerprint': 'fp-123', 'engine_version': '1.0.51',
           'till_version': '1.0.27'}


def _redeem(code, role='main', *, machine=None, ip='203.0.113.5'):
    return Client().post('/api/v1/install/redeem',
                         data=json.dumps({'code': code, 'role': role, 'machine': machine or MACHINE}),
                         content_type='application/json', REMOTE_ADDR=ip)


def _png(color=(139, 30, 45, 255), size=600):
    import io

    from PIL import Image
    image = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    for x in range(100, 500):
        for y in range(100, 500):
            image.putpixel((x, y), color)
    buf = io.BytesIO()
    image.save(buf, format='PNG')
    return buf.getvalue()


@pytest.fixture
def sultan(plans):
    tenant = Tenant.objects.create(org_name='Sultan Tandir', email='sultantandir@alpha.local',
                                   slug='sultan-tandir', country='TR', time_zone='Europe/Istanbul')
    return tenant


@pytest.fixture
def stack(sultan):
    server = Server.objects.create(name='Smart Food VPS', host='169.58.114.63')
    stack = CloudStack(
        tenant=sultan, server=server, slug='sultan', compose_project='sultan_tandir_cloud',
        stack_dir='/root/sultan-tandir-pos', api_domain='sultan-pos.169.58.114.63.nip.io',
        server_image='alpha_pos_server:sultan-tz-6c112ba', branch_id='sultan-tandir-main',
        admin_email='admin@sultantandir.local', status=CloudStack.Status.READY,
    )
    stack.branch_token_sealed = seal('branch-token-of-sultan-0123456789',
                                     purpose=stack.seal_purpose('branch_token'))
    stack.save()
    return stack


@pytest.fixture
def brand(sultan):
    pack = BrandPack.objects.create(pack_id='sultan-tandir', name='Sultan Tandir', tenant=sultan)
    brand = packer.default_brand('sultan-tandir', 'Sultan Tandir', 'TR')
    version = save_version(pack, brand, uploads={'mark.png': _png()})
    publish(pack, version)
    return version


def _create(vendor, tenant, **body):
    payload = {'tenant_id': tenant.pk, 'role': 'main'}
    payload.update(body)
    response = vendor.post('/install-codes', payload)
    assert response.status_code == 201, response.content
    return response.json()['data']


class TestCodes:
    def test_format_and_normalization(self):
        code = generate_code()
        assert len(code) == 14 and code[4] == code[9] == '-'
        assert set(code.replace('-', '')) <= set(ALPHABET)
        assert not set('01OI') & set(code)
        assert normalize_code(' k7qd-2mhx 9tpa ') == 'K7QD2MHX9TPA'

    def test_create_shows_code_once_with_qr_and_seals_secrets(self, vendor, sultan, stack, brand,
                                                              plans):
        data = _create(vendor, sultan, plan_id=plans['enterprise'].pk, cloud={'stack_id': stack.pk})
        assert data['state'] == 'ACTIVE'
        assert data['qr_svg'].startswith('data:image/svg+xml;base64,')
        assert data['code_hint'] == f"…{data['code'].replace('-', '')[-4:]}"
        assert data['cloud'] == {'sync_url': 'https://sultan-pos.169.58.114.63.nip.io/api/sync',
                                 'branch_id': 'sultan-tandir-main', 'has_branch_token': True,
                                 'stack_id': stack.pk}
        assert data['region'] == {'country': 'TR', 'time_zone': 'Europe/Istanbul',
                                  'language': 'tr', 'currency': 'TRY'}
        assert data['brand_version'] == {'pack_id': 'sultan-tandir', 'version': 1}
        expires = timezone.datetime.fromisoformat(data['expires_at'].replace('Z', '+00:00'))
        assert timedelta(hours=71) < expires - timezone.now() <= timedelta(hours=72)
        # Neither the code nor the branch token is stored in clear.
        detail = vendor.get(f"/install-codes/{data['id']}").json()['data']
        assert 'code' not in detail
        with connection.cursor() as cursor:
            cursor.execute('SELECT code_sealed, branch_token_sealed, code_hash FROM installs_installcode')
            sealed_code, sealed_token, code_hash = cursor.fetchone()
        assert data['code'] not in sealed_code and 'branch-token-of-sultan' not in sealed_token
        assert code_hash == hashlib.sha256(normalize_code(data['code']).encode()).hexdigest()
        assert ControlEvent.objects.filter(action='INSTALL_CODE_CREATE').count() == 1

    def test_reveal_is_audited_and_revoke_blocks(self, vendor, sultan):
        data = _create(vendor, sultan)
        revealed = vendor.post(f"/install-codes/{data['id']}/reveal")
        assert revealed.json()['data']['code'] == data['code']
        assert ControlEvent.objects.filter(action='INSTALL_CODE_REVEAL').count() == 1
        assert vendor.post(f"/install-codes/{data['id']}/revoke", {'reason': 'typo'}).status_code == 200
        assert vendor.post(f"/install-codes/{data['id']}/revoke").status_code == 409
        assert vendor.post(f"/install-codes/{data['id']}/reveal").status_code == 409
        response = _redeem(data['code'])
        assert response.status_code == 410
        assert response.json()['code'] == 'INSTALL_CODE_EXPIRED'

    def test_validation_and_permissions(self, vendor, reader, sultan):
        assert vendor.post('/install-codes', {'tenant_id': sultan.pk, 'role': 'boss'}).status_code == 422
        assert vendor.post('/install-codes', {'tenant_id': sultan.pk, 'max_uses': 0}).status_code == 422
        assert vendor.post('/install-codes', {'tenant_id': sultan.pk,
                                              'cloud': {'sync_url': 'ftp://x', 'branch_id': 'b'}}
                           ).status_code == 422
        # The engine's own rules for branch ids and tokens.
        for cloud in ({'sync_url': 'https://x/api/sync', 'branch_id': '-bad', 'branch_token': 'tok12345'},
                      {'sync_url': 'https://x/api/sync', 'branch_id': 'main', 'branch_token': 'has space 1'}):
            assert vendor.post('/install-codes', {'tenant_id': sultan.pk, 'cloud': cloud}).status_code == 422
        assert reader.post('/install-codes', {'tenant_id': sultan.pk}).status_code == 403
        assert reader.get('/install-codes').status_code == 200

    def test_listing_by_state(self, vendor, sultan):
        active = _create(vendor, sultan)
        used = _create(vendor, sultan, role='terminal')
        assert _redeem(used['code'], 'terminal').status_code == 200
        ids = [row['id'] for row in vendor.get('/install-codes?state=ACTIVE').json()['results']]
        assert ids == [active['id']]


class TestRedeem:
    def test_main_till_gets_licence_cloud_region_and_brand(self, vendor, sultan, stack, brand, plans):
        code = _create(vendor, sultan, plan_id=plans['enterprise'].pk, cloud={'stack_id': stack.pk})
        response = _redeem(code['code'].lower().replace('-', ' '))
        assert response.status_code == 200, response.content
        data = response.json()['data']
        assert data['tenant'] == {'id': sultan.pk, 'name': 'Sultan Tandir'}
        assert data['license']['status'] == 'EXPIRED'  # bound plan, wallet empty, nothing paid yet
        assert data['license']['plan'] == 'Enterprise'
        key = LicenseKey.lookup_by_cleartext(data['license']['key'])
        assert key.tenant == sultan and key.label == 'KASSA-1' and key.role == 'main'
        assert Subscription.objects.get(tenant=sultan).plan == plans['enterprise']
        assert data['cloud'] == {'sync_url': 'https://sultan-pos.169.58.114.63.nip.io/api/sync',
                                 'branch_id': 'sultan-tandir-main',
                                 'branch_token': 'branch-token-of-sultan-0123456789'}
        assert data['region'] == {'time_zone': 'Europe/Istanbul', 'language': 'tr',
                                  'currency': 'TRY', 'country': 'TR'}
        assert data['brand_pack']['version'] == 1
        assert data['brand_pack']['sha256'] == brand.archive_sha256
        url = data['brand_pack']['url']
        assert url.startswith('http://testserver/api/v1/install/brand/') and url.endswith('.alphabrand')
        # Single use.
        again = _redeem(code['code'])
        assert again.status_code == 410 and again.json()['code'] == 'INSTALL_CODE_USED'
        redemption = InstallRedemption.objects.get()
        assert (redemption.hostname, redemption.engine_version, redemption.till_version) == (
            'KASSA-1', '1.0.51', '1.0.27')
        event = ControlEvent.objects.get(action='INSTALL_CODE_REDEEM')
        assert event.actor is None and event.license_key == key

    def test_brand_link_is_one_time_with_a_small_retry_budget(self, vendor, sultan, brand):
        code = _create(vendor, sultan, role='terminal')
        url = _redeem(code['code'], 'terminal').json()['data']['brand_pack']['url']
        path = url.replace('http://testserver', '')
        for _ in range(3):
            response = Client().get(path)
            assert response.status_code == 200
            assert response['X-Content-SHA256'] == brand.archive_sha256
            assert hashlib.sha256(response.content).hexdigest() == brand.archive_sha256
        assert Client().get(path).status_code == 410
        assert Client().get('/api/v1/install/brand/nope.alphabrand').status_code == 404

    def test_terminal_carries_no_secrets(self, vendor, sultan, stack, plans):
        code = _create(vendor, sultan, role='terminal', plan_id=plans['basic'].pk,
                       cloud={'stack_id': stack.pk})
        assert code['cloud'] is None and code['plan'] is None
        data = _redeem(code['code'], 'terminal').json()['data']
        assert data['license'] is None and data['cloud'] is None
        assert not LicenseKey.objects.exists()

    def test_errors(self, vendor, sultan):
        assert _redeem('AAAA-BBBB-CCCC').json()['code'] == 'INSTALL_CODE_UNKNOWN'
        assert _redeem('AAAA-BBBB-CCCC').status_code == 404
        assert _redeem('short').status_code == 422
        code = _create(vendor, sultan)
        mismatch = _redeem(code['code'], 'terminal')
        assert mismatch.status_code == 409 and mismatch.json()['code'] == 'INSTALL_CODE_ROLE'
        InstallCode.objects.filter(pk=code['id']).update(expires_at=timezone.now() - timedelta(seconds=1))
        expired = _redeem(code['code'])
        assert expired.status_code == 410 and expired.json()['code'] == 'INSTALL_CODE_EXPIRED'

    def test_n_uses(self, vendor, sultan):
        code = _create(vendor, sultan, max_uses=2)
        assert _redeem(code['code']).status_code == 200
        assert _redeem(code['code'], machine={'hostname': 'KASSA-2'}).status_code == 200
        assert _redeem(code['code']).status_code == 410
        assert LicenseKey.objects.filter(tenant=sultan).count() == 2

    def test_suspended_restaurant_stays_suspended(self, vendor, sultan):
        existing, _ = LicenseKey.issue(sultan)
        existing.status = LicenseKey.Status.SUSPENDED
        existing.save()
        code = _create(vendor, sultan)
        data = _redeem(code['code']).json()['data']
        assert data['license']['status'] == 'SUSPENDED'
        assert LicenseKey.lookup_by_cleartext(data['license']['key']).status == 'SUSPENDED'

    @override_settings(INSTALL_REDEEM_MAX_FAILURES=3)
    def test_rate_limit_per_ip(self, vendor, sultan):
        for _ in range(3):
            assert _redeem('AAAA-BBBB-CCCC', ip='198.51.100.7').status_code == 404
        blocked = _redeem('AAAA-BBBB-CCCC', ip='198.51.100.7')
        assert blocked.status_code == 429
        assert blocked['Retry-After'] == '900'
        assert blocked.json()['code'] == 'RATE_LIMITED'
        # A valid code from the blocked IP waits too; another IP is fine.
        code = _create(vendor, sultan)
        assert _redeem(code['code'], ip='198.51.100.7').status_code == 429
        assert _redeem(code['code'], ip='198.51.100.8').status_code == 200

    def test_contract_shape(self, vendor, sultan, plans):
        code = _create(vendor, sultan, plan_id=plans['pro'].pk,
                       cloud={'sync_url': 'https://x.example/api/sync', 'branch_id': 'main-1',
                              'branch_token': 'typed-token-123456'})
        body = _redeem(code['code']).json()
        assert body['success'] is True
        assert set(body['data']) == {'server_now', 'tenant', 'license', 'cloud', 'region', 'brand_pack'}
        assert set(body['data']['license']) >= {'key', 'status', 'plan', 'paid_through'}
        assert body['data']['cloud']['branch_token'] == 'typed-token-123456'
        assert body['data']['brand_pack'] is None


@pytest.mark.django_db
def test_a_code_can_carry_no_brand(vendor, sultan, brand):
    data = _create(vendor, sultan, role='terminal', brand_version=False)
    assert data['brand_version'] is None
    assert _redeem(data['code'], 'terminal').json()['data']['brand_pack'] is None
    assert _create(vendor, sultan, role='terminal')['brand_version'] == {'pack_id': 'sultan-tandir',
                                                                        'version': 1}

