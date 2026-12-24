"""Licence lock fix (found 2026-12-15).

The till enforces the heartbeat's ``expires_at`` offline. It used to be the
bare ``paid_through``, so a control-center outage spanning the monthly renewal
locked paying restaurants at that instant. Now ``expires_at`` is
``paid_through + grace_days`` and a paying restaurant is renewed
``BILLING_RENEW_AHEAD_DAYS`` early.
"""
import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.test import Client, override_settings
from django.utils import timezone

from billing.models import Payment, Subscription
from billing.services.billing import renew_ahead, resolve, settle
from licenses.models import LicenseKey
from tenants.models import Tenant


pytestmark = pytest.mark.django_db

ENTERPRISE = Decimal('750000.00')


def _parse(value):
    from datetime import datetime
    return datetime.fromisoformat(value)


def _tenant(balance=0, *, paid_through=None, price=ENTERPRISE, grace=3,
            period=30, status=Subscription.Status.ACTIVE, email='sf@x.local'):
    tenant = Tenant.objects.create(
        org_name='Smart Food', email=email, balance=Decimal(balance),
    )
    sub = Subscription.objects.create(
        tenant=tenant, price=price, period_days=period, grace_days=grace,
        warn_days=3, paid_through=paid_through, status=status,
    )
    row, key = LicenseKey.issue(tenant)
    return tenant, sub, row, key


def _beat(key, body=None):
    response = Client().post(
        '/api/v1/heartbeat',
        data=json.dumps(body or {'sent_at': timezone.now().isoformat()}),
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {key}',
    )
    assert response.status_code == 200, response.content
    return response


def _signature_ok(response, key):
    """Verify exactly like the till (alpha_pos_core heartbeat.py)."""
    body = response.json()
    raw = json.dumps(body, separators=(',', ':'), sort_keys=True).encode('utf-8')
    expected = hmac.new(key.encode('utf-8'), raw, hashlib.sha256).hexdigest()
    return response['X-Response-Signature'] == f'sha256={expected}'


class TestHeartbeatExpiry:
    def test_expires_at_is_paid_through_plus_grace(self):
        paid_through = timezone.now() + timedelta(days=10)
        _, sub, _, key = _tenant(0, paid_through=paid_through)
        response = _beat(key)
        body = response.json()
        assert body['status'] == 'ACTIVE'
        assert _parse(body['expires_at']) == paid_through + timedelta(days=3)
        assert _parse(body['paid_through']) == paid_through
        assert body['grace_until'] == body['expires_at']
        assert _parse(body['renews_from']) == paid_through - timedelta(days=3)
        assert body['check_now'] is False
        # New fields are part of the signed body and still verify.
        assert _signature_ok(response, key)

    def test_in_grace_still_reports_the_end_of_grace(self):
        paid_through = timezone.now() - timedelta(days=1)
        _, _, _, key = _tenant(0, paid_through=paid_through)
        body = _beat(key).json()
        assert body['status'] == 'ACTIVE'
        assert body['in_grace'] is True
        assert _parse(body['expires_at']) == paid_through + timedelta(days=3)

    def test_zero_grace_locks_at_paid_through(self):
        paid_through = timezone.now() + timedelta(days=10)
        _, _, _, key = _tenant(0, paid_through=paid_through, grace=0)
        assert _parse(_beat(key).json()['expires_at']) == paid_through

    def test_canceled_subscription_locks_at_paid_through(self):
        paid_through = timezone.now() + timedelta(days=5)
        _, _, _, key = _tenant(
            ENTERPRISE * 2, paid_through=paid_through,
            status=Subscription.Status.CANCELED,
        )
        body = _beat(key).json()
        assert _parse(body['expires_at']) == paid_through
        assert body['renews_from'] is None

    def test_free_plan_never_expires(self):
        _, _, _, key = _tenant(0, price=Decimal('0'))
        body = _beat(key).json()
        assert body['status'] == 'ACTIVE'
        assert body['expires_at'] is None
        assert body['paid_through'] is None


class TestEarlyRenewal:
    def test_charges_inside_the_window_and_continues_the_period(self):
        paid_through = timezone.now() + timedelta(days=2)
        tenant, sub, _, key = _tenant(ENTERPRISE * 3, paid_through=paid_through)
        body = _beat(key).json()
        sub.refresh_from_db()
        tenant.refresh_from_db()
        # Charged once, and the new period starts where the old one ends.
        assert tenant.balance == ENTERPRISE * 2
        assert sub.paid_through == paid_through + timedelta(days=30)
        assert _parse(body['paid_through']) == sub.paid_through
        assert _parse(body['expires_at']) == sub.paid_through + timedelta(days=3)
        assert body['warn'] is False
        charge = Payment.objects.get(tenant=tenant, kind=Payment.Kind.CHARGE)
        assert 'early renewal' in charge.note
        # Idempotent: the next heartbeats in the same window charge nothing.
        _beat(key)
        _beat(key)
        tenant.refresh_from_db()
        assert tenant.balance == ENTERPRISE * 2
        assert Payment.objects.filter(kind=Payment.Kind.CHARGE).count() == 1

    def test_no_charge_before_the_window(self):
        paid_through = timezone.now() + timedelta(days=5)
        tenant, sub, _, key = _tenant(ENTERPRISE * 3, paid_through=paid_through)
        _beat(key)
        tenant.refresh_from_db()
        sub.refresh_from_db()
        assert tenant.balance == ENTERPRISE * 3
        assert sub.paid_through == paid_through

    def test_short_wallet_is_not_charged_and_warns(self):
        paid_through = timezone.now() + timedelta(days=2)
        tenant, sub, _, key = _tenant(Decimal('100000'), paid_through=paid_through)
        body = _beat(key).json()
        tenant.refresh_from_db()
        assert tenant.balance == Decimal('100000')
        assert body['warn'] is True
        assert _parse(body['expires_at']) == paid_through + timedelta(days=3)

    @override_settings(BILLING_RENEW_AHEAD_DAYS=0)
    def test_window_can_be_switched_off(self):
        paid_through = timezone.now() + timedelta(hours=1)
        tenant, _, _, key = _tenant(ENTERPRISE, paid_through=paid_through)
        _beat(key)
        tenant.refresh_from_db()
        assert tenant.balance == ENTERPRISE

    @override_settings(BILLING_RENEW_AHEAD_DAYS=3)
    def test_short_period_is_never_charged_twice_in_a_row(self):
        now = timezone.now()
        tenant, sub, _, _ = _tenant(
            Decimal('100'), price=Decimal('10'), period=1,
            paid_through=now + timedelta(hours=6),
        )
        assert renew_ahead(sub) == timedelta(hours=12)
        for _ in range(5):
            settle(sub, now=now)
        tenant.refresh_from_db()
        assert tenant.balance == Decimal('90')

    def test_lapsed_subscription_still_restarts_at_the_charge(self):
        now = timezone.now()
        tenant, sub, _, _ = _tenant(
            ENTERPRISE, paid_through=now - timedelta(days=10),
        )
        settle(sub, now=now)
        sub.refresh_from_db()
        assert sub.paid_through == now + timedelta(days=30)

    def test_daily_job_renews_early_too(self):
        paid_through = timezone.now() + timedelta(days=1)
        tenant, sub, _, _ = _tenant(ENTERPRISE, paid_through=paid_through)
        call_command('bill_subscriptions', '--no-email')
        sub.refresh_from_db()
        assert sub.paid_through == paid_through + timedelta(days=30)


class TestOutageAcrossTheRenewal:
    """The 2026-12-15 case: Smart Food renews at T; the control center is
    unreachable from before T until after T."""

    def test_paying_restaurant_renewed_before_the_outage_keeps_working(self):
        renewal = timezone.now() + timedelta(days=2)  # T, two days ahead
        tenant, sub, _, key = _tenant(ENTERPRISE * 9, paid_through=renewal)
        # Last heartbeat that reaches the server before the outage begins.
        body = _beat(key).json()
        lock = _parse(body['expires_at'])
        # The till's offline lock moment is a month past T — an outage of a
        # few days across T locks nobody (it used to be T itself).
        assert lock == renewal + timedelta(days=33)
        assert lock > renewal + timedelta(days=7)

    def test_outage_starting_before_the_window_still_has_the_grace(self):
        renewal = timezone.now() + timedelta(days=5)  # beat happens 5 d before T
        tenant, sub, _, key = _tenant(ENTERPRISE * 9, paid_through=renewal)
        body = _beat(key).json()
        lock = _parse(body['expires_at'])
        # Not renewed yet (outside the window) but the till keeps going for
        # the whole grace cushion after T instead of locking at T.
        assert lock == renewal + timedelta(days=3)
        # When the server is back during grace, the next beat renews.
        later = renewal + timedelta(days=1)
        result = resolve(tenant, now=later)
        sub.refresh_from_db()
        assert result.status == 'ACTIVE'
        assert sub.paid_through == later + timedelta(days=30)


class TestCheckNow:
    def test_delivered_once_per_request(self):
        _, _, row, key = _tenant(0, price=Decimal('0'))
        row.check_now_at = timezone.now()
        row.save(update_fields=['check_now_at'])
        assert _beat(key).json()['check_now'] is True
        assert _beat(key).json()['check_now'] is False
        row.refresh_from_db()
        assert row.check_now_delivered_at is not None
        # A new request is delivered again.
        row.check_now_at = timezone.now()
        row.save(update_fields=['check_now_at'])
        assert _beat(key).json()['check_now'] is True


class TestResolveNumbers:
    def test_locks_at_renews_from_and_covered(self):
        now = timezone.now()
        tenant, sub, _, _ = _tenant(
            ENTERPRISE, paid_through=now + timedelta(days=20),
        )
        result = resolve(tenant, now=now, charge=False)
        assert result.locks_at == sub.paid_through + timedelta(days=3)
        assert result.renews_from == sub.paid_through - timedelta(days=3)
        assert result.next_charge == ENTERPRISE
        assert result.covered is True
