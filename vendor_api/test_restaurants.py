"""Restaurants 360°, portfolio chips, contacts/notes, messages, check now, fleet."""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from billing.models import Subscription
from billing.services.billing import bind_plan_to_subscription
from licenses.models import ControlEvent, HeartbeatEvent, LicenseKey
from servers.models import CloudStack, Server
from tenants.models import Tenant, TenantContact


pytestmark = pytest.mark.django_db


def _restaurant(name, email, *, plan=None, balance='0', paid_days=None, slug=''):
    tenant = Tenant.objects.create(org_name=name, email=email, balance=Decimal(balance), slug=slug)
    if plan is not None:
        sub = Subscription(tenant=tenant)
        bind_plan_to_subscription(sub, plan)
        if paid_days is not None:
            sub.paid_through = timezone.now() + timedelta(days=paid_days)
        sub.save()
    return tenant


def _till(tenant, *, minutes_ago=None, version='1.0.50', payload=None):
    key, _ = LicenseKey.issue(tenant)
    if minutes_ago is not None:
        event = HeartbeatEvent.objects.create(license_key=key, client_version=version,
                                              payload=payload or {})
        HeartbeatEvent.objects.filter(pk=event.pk).update(
            received_at=timezone.now() - timedelta(minutes=minutes_ago))
    return key


@pytest.fixture
def fleet(plans):
    smart = _restaurant('Smart Food', 'sf@alpha.local', plan=plans['enterprise'],
                        balance='7100000', paid_days=20, slug='smart-food')
    _till(smart, minutes_ago=2, payload={'metrics': {'orders_24h': 112}, 'till_version': '1.0.23'})
    shehir = _restaurant('Şehir Cafe', 'shehir@alpha.local', plan=plans['pro'], balance='0',
                         paid_days=4, slug='shehir')
    _till(shehir, minutes_ago=60 * 30)  # silent 30 h
    sultan = _restaurant('Sultan Tandir', 'sultan@alpha.local', plan=plans['enterprise'],
                         balance='0', paid_days=358, slug='sultan-tandir')
    _till(sultan, minutes_ago=5, payload={'till_version': '1.0.26'})
    lapsed = _restaurant('Old Cafe', 'old@alpha.local', plan=plans['basic'], balance='0',
                         paid_days=-10)
    _till(lapsed, minutes_ago=10)
    return {'smart': smart, 'shehir': shehir, 'sultan': sultan, 'lapsed': lapsed}


class TestPortfolio:
    def test_chips_and_next_renewal(self, vendor, fleet):
        response = vendor.get('/restaurants?page_size=50')
        assert response.status_code == 200
        rows = {row['org_name']: row for row in response.json()['results']}
        assert rows['Smart Food']['chips'] == ['OK']
        assert rows['Smart Food']['next_renewal']['covered'] is True
        assert rows['Smart Food']['tills'] == {'total': 1, 'online': 1, 'quiet': 0, 'revoked': 0}
        # Şehir: locks in 4 + 3 days, wallet empty, till silent 30 h.
        assert set(rows['Şehir Cafe']['chips']) == {'LICENCE_EXPIRING', 'TILLS_OFFLINE', 'BALANCE_LOW'}
        # Sultan: paid a year ahead; the empty wallet only matters near the charge.
        assert rows['Sultan Tandir']['chips'] == ['OK']
        assert rows['Sultan Tandir']['next_renewal']['covered'] is False
        assert rows['Sultan Tandir']['next_renewal']['days_left'] >= 357
        assert rows['Old Cafe']['status'] == 'EXPIRED'
        assert 'EXPIRED' in rows['Old Cafe']['chips']

    def test_listing_never_charges_a_wallet(self, vendor, plans):
        tenant = _restaurant('Due', 'due@alpha.local', plan=plans['basic'], balance='500000',
                             paid_days=1)
        vendor.get('/restaurants')
        vendor.get(f'/restaurants/{tenant.pk}')
        vendor.get('/fleet')
        tenant.refresh_from_db()
        assert tenant.balance == Decimal('500000')

    def test_chip_filter_search_and_sort(self, vendor, fleet):
        offline = vendor.get('/restaurants?chip=TILLS_OFFLINE').json()['results']
        assert [r['org_name'] for r in offline] == ['Şehir Cafe']
        assert [r['org_name'] for r in vendor.get('/restaurants?q=sultan').json()['results']] == [
            'Sultan Tandir']
        ranked = vendor.get('/restaurants?sort=attention').json()['results']
        assert ranked[0]['org_name'] == 'Old Cafe'
        assert ranked[-1]['chips'] == ['OK']

    def test_cloud_down_chip(self, vendor, fleet):
        server = Server.objects.create(name='VPS', host='169.58.114.63')
        CloudStack.objects.create(
            tenant=fleet['sultan'], server=server, slug='sultan', compose_project='sultan_cloud',
            stack_dir='/root/sultan-pos', api_domain='sultan-pos.169.58.114.63.nip.io',
            server_image='alpha_pos_server:663a277', branch_id='sultan-tandir-main',
            admin_email='admin@sultan.local', status=CloudStack.Status.READY,
            health_status='down', health_checked_at=timezone.now(),
        )
        row = [r for r in vendor.get('/restaurants').json()['results']
               if r['org_name'] == 'Sultan Tandir'][0]
        assert 'CLOUD_DOWN' in row['chips']
        assert row['cloud']['health_status'] == 'down'


class TestRestaurant360:
    def test_create_with_plan_and_profile(self, vendor, plans):
        response = vendor.post('/restaurants', {
            'org_name': 'Sultan Tandir', 'email': 'SultanTandir@alpha.local', 'city': 'Istanbul',
            'country': 'tr', 'time_zone': 'Europe/Istanbul', 'plan_id': plans['enterprise'].pk,
        }, key='new-restaurant-1')
        assert response.status_code == 201, response.content
        data = response.json()['data']
        assert data['restaurant']['slug'] == 'sultan-tandir'
        assert data['restaurant']['profile']['country'] == 'TR'
        assert data['subscription']['plan']['code'] == 'enterprise'
        assert data['subscription']['paid_through'] is None  # bound, never charged
        steps = {s['key']: s['done'] for s in data['setup']['steps']}
        assert steps == {'restaurant': True, 'plan': True, 'brand': False, 'cloud': False,
                         'install_code': False, 'installer': False, 'first_till': False}
        assert ControlEvent.objects.filter(action='TENANT_CREATE').count() == 1
        # Idempotent replay.
        again = vendor.post('/restaurants', {
            'org_name': 'Sultan Tandir', 'email': 'SultanTandir@alpha.local', 'city': 'Istanbul',
            'country': 'tr', 'time_zone': 'Europe/Istanbul', 'plan_id': plans['enterprise'].pk,
        }, key='new-restaurant-1')
        assert again.json() == response.json()
        assert Tenant.objects.count() == 1
        # Same email again → conflict; slug taken → conflict.
        assert vendor.post('/restaurants', {'org_name': 'X', 'email': 'sultantandir@alpha.local'}
                           ).status_code == 409
        assert vendor.post('/restaurants', {'org_name': 'Y', 'email': 'y@alpha.local',
                                            'slug': 'sultan-tandir'}).json()['code'] == 'slug_conflict'

    def test_detail_tills_and_patch(self, vendor, fleet):
        smart = fleet['smart']
        data = vendor.get(f'/restaurants/{smart.pk}').json()['data']
        till = data['tills'][0]
        assert till['licence_state'] == 'ACTIVE'
        assert till['last_heartbeat']['orders_24h'] == 112
        assert till['last_heartbeat']['till_version'] == '1.0.23'
        assert till['last_heartbeat']['engine_version'] == '1.0.50'
        assert till['hours_quiet'] < 1
        patched = vendor.patch(f'/restaurants/{smart.pk}', {'city': 'Tashkent', 'country': 'UZ',
                                                            'update_channel': 'stable'})
        assert patched.status_code == 200
        assert patched.json()['data']['restaurant']['profile']['update_channel'] == 'stable'
        assert vendor.patch(f'/restaurants/{smart.pk}', {'country': 'Uzbekistan'}).status_code == 422
        assert vendor.patch(f'/restaurants/{smart.pk}', {'balance': '1'}).status_code == 422

    def test_subscription_bind_creates_missing_subscription(self, vendor, plans):
        tenant = Tenant.objects.create(org_name='New', email='new@alpha.local')
        response = vendor.post(f'/restaurants/{tenant.pk}/subscription', {'plan_id': plans['pro'].pk})
        assert response.status_code == 200
        assert Subscription.objects.get(tenant=tenant).price == Decimal('350000')

    def test_reader_cannot_write(self, reader, fleet):
        smart = fleet['smart']
        assert reader.get(f'/restaurants/{smart.pk}').status_code == 200
        assert reader.patch(f'/restaurants/{smart.pk}', {'city': 'X'}).status_code == 403
        assert reader.post('/restaurants', {'org_name': 'X', 'email': 'x@x.local'}).status_code == 403
        assert reader.post(f'/restaurants/{smart.pk}/contacts', {'name': 'A'}).status_code == 403
        assert reader.post(f'/restaurants/{smart.pk}/check-now').status_code == 403


class TestContactsAndNotes:
    def test_contact_crud_keeps_one_primary(self, vendor, fleet):
        tenant = fleet['sultan']
        first = vendor.post(f'/restaurants/{tenant.pk}/contacts', {
            'name': 'Mehmet', 'role': 'owner', 'phone': '+90 532 000 00 00', 'is_primary': True})
        assert first.status_code == 201
        second = vendor.post(f'/restaurants/{tenant.pk}/contacts', {
            'name': 'Aziz', 'role': 'manager', 'email': 'aziz@sultan.local', 'is_primary': True})
        assert second.status_code == 201
        assert TenantContact.objects.filter(tenant=tenant, is_primary=True).count() == 1
        contact_id = first.json()['data']['id']
        assert vendor.patch(f'/restaurants/{tenant.pk}/contacts/{contact_id}',
                            {'telegram': '@mehmet'}).json()['data']['telegram'] == '@mehmet'
        assert vendor.post(f'/restaurants/{tenant.pk}/contacts', {'name': ''}).status_code == 422
        assert vendor.post(f'/restaurants/{tenant.pk}/contacts',
                           {'name': 'B', 'email': 'nope'}).status_code == 422
        assert vendor.delete(f'/restaurants/{tenant.pk}/contacts/{contact_id}').status_code == 200
        assert len(vendor.get(f'/restaurants/{tenant.pk}').json()['data']['contacts']) == 1
        assert ControlEvent.objects.filter(action='CONTACT_CHANGE').count() == 4

    def test_notes(self, vendor, fleet):
        tenant = fleet['sultan']
        note = vendor.post(f'/restaurants/{tenant.pk}/notes', {'body': 'Wholesale asked for.'})
        assert note.status_code == 201
        assert note.json()['data']['author']['username'] == 'owner'
        note_id = note.json()['data']['id']
        assert vendor.patch(f'/restaurants/{tenant.pk}/notes/{note_id}', {'pinned': True}
                            ).json()['data']['pinned'] is True
        assert vendor.post(f'/restaurants/{tenant.pk}/notes', {'body': ''}).status_code == 422
        assert vendor.delete(f'/restaurants/{tenant.pk}/notes/{note_id}').status_code == 200


class TestMessagesAndCheckNow:
    def test_restaurant_banner_skips_revoked(self, vendor, fleet):
        tenant = fleet['smart']
        revoked = _till(tenant)
        revoked.status = LicenseKey.Status.REVOKED
        revoked.save()
        response = vendor.post(f'/restaurants/{tenant.pk}/message', {'message': 'Update tonight'})
        assert response.json()['data']['affected_license_count'] == 1
        assert LicenseKey.objects.filter(tenant=tenant, message='Update tonight').count() == 1
        cleared = vendor.delete(f'/restaurants/{tenant.pk}/message')
        assert cleared.status_code == 200
        assert not LicenseKey.objects.filter(tenant=tenant).exclude(message='').exists()

    def test_check_now_is_delivered_by_the_heartbeat(self, vendor, plans):
        import json

        from django.test import Client
        tenant = _restaurant('Smart', 'smart@alpha.local')
        key, cleartext = LicenseKey.issue(tenant)
        assert vendor.post(f'/licenses/{key.pk}/check-now').status_code == 200
        data = vendor.get(f'/restaurants/{tenant.pk}').json()['data']['tills'][0]['check_now']
        assert data['requested_at'] and data['delivered_at'] is None
        beat = Client().post('/api/v1/heartbeat', data=json.dumps({}),
                             content_type='application/json',
                             HTTP_AUTHORIZATION=f'Bearer {cleartext}')
        assert beat.json()['check_now'] is True
        data = vendor.get(f'/restaurants/{tenant.pk}').json()['data']['tills'][0]['check_now']
        assert data['delivered_at'] is not None
        assert vendor.post(f'/restaurants/{tenant.pk}/check-now').json()['data'][
            'affected_license_count'] == 1


class TestFleet:
    def test_board(self, vendor, fleet):
        response = vendor.get('/fleet?quiet_hours=24&expiring_days=7')
        assert response.status_code == 200
        data = response.json()['data']
        assert data['counts']['tills_total'] == 4
        assert data['counts']['tills_quiet'] == 1
        assert data['quiet_tills'][0]['tenant']['org_name'] == 'Şehir Cafe'
        assert data['quiet_tills'][0]['hours_quiet'] >= 29
        expiring = {row['tenant']['org_name'] for row in data['expiring']}
        assert expiring == {'Şehir Cafe', 'Old Cafe'}
        assert data['versions'][0]['version'] == '1.0.50'
        assert data['versions'][0]['count'] == 4
        assert {v['version'] for v in data['till_versions']} == {'1.0.23', '1.0.26'}
        assert data['thresholds']['renew_ahead_days'] == 3
        assert vendor.get('/fleet?quiet_hours=0').status_code == 422


def _queries(vendor, path):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    with CaptureQueriesContext(connection) as ctx:
        assert vendor.get(path).status_code == 200
    return len(ctx.captured_queries)


def test_portfolio_and_fleet_stay_cheap(vendor, plans):
    """About three queries per restaurant (its billing), not per till."""
    def add(count):
        for i in range(count):
            tenant = _restaurant(f'R{Tenant.objects.count()}', f'r{Tenant.objects.count()}@x.local',
                                 plan=plans['pro'], paid_days=10)
            for _ in range(3):
                _till(tenant, minutes_ago=5)
    add(5)
    small = (_queries(vendor, '/restaurants?page_size=200'), _queries(vendor, '/fleet'))
    add(10)
    large = (_queries(vendor, '/restaurants?page_size=200'), _queries(vendor, '/fleet'))
    for before, after in zip(small, large):
        assert after - before <= 10 * 4
