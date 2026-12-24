"""Restaurant portfolio numbers: tills with their latest heartbeat, state
chips, next renewal, fleet health. Read-only: never charges a wallet
(``resolve(..., charge=False)`` everywhere)."""
from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.db.models import OuterRef, Subquery
from django.utils import timezone

from billing.services.billing import resolve
from licenses.models import HeartbeatEvent, LicenseKey
from vendor_api.serializers import heartbeat_health, iso, license_data, money


CHIP_ORDER = ('EXPIRED', 'SUSPENDED', 'LICENCE_EXPIRING', 'CLOUD_DOWN', 'TILLS_OFFLINE',
              'BALANCE_LOW', 'OK')
STACK_STALE_MINUTES = 30


def attach_latest_heartbeats(keys):
    """Set ``_latest_heartbeat`` on every key with two queries in total."""
    keys = list(keys)
    if not keys:
        return keys
    latest = HeartbeatEvent.objects.filter(license_key=OuterRef('pk')).order_by('-received_at')
    ids = dict(
        LicenseKey.objects.filter(pk__in=[k.pk for k in keys])
        .annotate(latest_id=Subquery(latest.values('pk')[:1]))
        .values_list('pk', 'latest_id')
    )
    events = HeartbeatEvent.objects.in_bulk([i for i in ids.values() if i])
    for key in keys:
        event = events.get(ids.get(key.pk))
        key._latest_heartbeat = event if event is not None else False
    return keys


def _event(key):
    event = getattr(key, '_latest_heartbeat', None)
    return event or None


def till_data(key, *, now, billing=None):
    """v1 license_data + what the 360° page and fleet board need."""
    event = _event(key)
    # license_data() resolves billing per key; pass the tenant's result in.
    data = license_data(key, now=now)
    payload = event.payload if event and isinstance(event.payload, dict) else {}
    metrics = payload.get('metrics') if isinstance(payload.get('metrics'), dict) else {}
    if data.get('last_heartbeat') is not None:
        data['last_heartbeat'].update({
            'orders_24h': metrics.get('orders_24h'),
            'till_version': str(payload.get('till_version') or '')[:40],
            'engine_version': str(payload.get('engine_version') or event.client_version or '')[:40],
            'hostname': str(payload.get('hostname') or '')[:120],
        })
    if key.status == LicenseKey.Status.ACTIVE and billing is not None:
        state = billing.status
    else:
        state = data['computed_status']
    data.update({
        'label': key.label,
        'role': key.role,
        'licence_state': state,
        'banner': key.message,
        'check_now': ({'requested_at': iso(key.check_now_at),
                       'delivered_at': iso(key.check_now_delivered_at)}
                      if key.check_now_at else None),
        'hours_quiet': (round((now - event.received_at).total_seconds() / 3600, 1)
                        if event else None),
    })
    return data


def is_quiet(key, *, now, hours):
    if key.status == LicenseKey.Status.REVOKED:
        return False
    event = _event(key)
    return event is None or (now - event.received_at) > timedelta(hours=hours)


def next_renewal(sub, result, *, now):
    if sub is None or result.next_charge is None or result.paid_through is None:
        return None
    if sub.status != sub.Status.ACTIVE:
        return None
    seconds = (result.paid_through - now).total_seconds()
    return {
        'at': iso(result.paid_through),
        'amount': money(result.next_charge),
        'covered': result.covered,
        'renews_from': iso(result.renews_from),
        'locks_at': iso(result.locks_at),
        'days_left': int(seconds // 86400) if seconds > 0 else 0,
    }


def stack_health(stack, *, now):
    """ok | slow | down | unknown, counting a stale check on a ready stack as down."""
    status = stack.health_status or 'unknown'
    if stack.status == stack.Status.READY:
        if stack.health_checked_at is None:
            return 'unknown'
        if now - stack.health_checked_at > timedelta(minutes=STACK_STALE_MINUTES):
            return 'down' if status == 'down' else 'unknown'
    return status


def compute_chips(*, status, keys, result, sub, stacks, now):
    quiet_hours = settings.FLEET_QUIET_HOURS
    expiring_days = settings.FLEET_EXPIRING_DAYS
    chips = []
    if status == 'EXPIRED':
        chips.append('EXPIRED')
    if status == 'SUSPENDED':
        chips.append('SUSPENDED')
    if (status == 'ACTIVE' and result.locks_at and not result.covered
            and result.locks_at - now <= timedelta(days=expiring_days)):
        chips.append('LICENCE_EXPIRING')
    if any(stack_health(s, now=now) == 'down' for s in stacks):
        chips.append('CLOUD_DOWN')
    if any(is_quiet(k, now=now, hours=quiet_hours) for k in keys):
        chips.append('TILLS_OFFLINE')
    # Only worth a chip when the next charge is near: a restaurant prepaid a
    # year ahead with an empty wallet is fine for months.
    due_soon = result.paid_through is not None and (
        result.paid_through - now <= timedelta(days=settings.FLEET_BALANCE_LOW_DAYS))
    if (sub is not None and sub.status == sub.Status.ACTIVE and result.next_charge
            and not result.covered and status != 'EXPIRED' and due_soon):
        chips.append('BALANCE_LOW')
    return [c for c in CHIP_ORDER if c in chips] or ['OK']


def tenant_status(keys, result):
    total = len(keys)
    revoked = sum(k.status == LicenseKey.Status.REVOKED for k in keys)
    suspended = sum(k.status == LicenseKey.Status.SUSPENDED for k in keys)
    if total and revoked == total:
        return 'REVOKED'
    if total - revoked and suspended == total - revoked:
        return 'SUSPENDED'
    return result.status


class Portfolio:
    """Everything about a set of tenants, loaded with a handful of queries."""

    def __init__(self, tenants, *, now=None):
        from brands.models import BrandPack
        from servers.models import CloudStack

        self.now = now or timezone.now()
        self.tenants = list(tenants)
        ids = [t.pk for t in self.tenants]
        keys = attach_latest_heartbeats(
            LicenseKey.objects.filter(tenant_id__in=ids).select_related('tenant')
            .order_by('-created_at')
        )
        self.keys = defaultdict(list)
        for key in keys:
            self.keys[key.tenant_id].append(key)
        self.stacks = defaultdict(list)
        for stack in CloudStack.objects.filter(tenant_id__in=ids).select_related('server'):
            self.stacks[stack.tenant_id].append(stack)
        self.packs = {
            p.tenant_id: p for p in
            BrandPack.objects.filter(tenant_id__in=ids).select_related('published_version')
        }
        self.results = {t.pk: resolve(t, now=self.now, charge=False) for t in self.tenants}

    def subscription(self, tenant):
        return getattr(tenant, 'subscription', None)

    def row(self, tenant):
        now = self.now
        keys = self.keys.get(tenant.pk, [])
        result = self.results[tenant.pk]
        sub = self.subscription(tenant)
        stacks = self.stacks.get(tenant.pk, [])
        status = tenant_status(keys, result)
        quiet_hours = settings.FLEET_QUIET_HOURS
        seen = [e.received_at for e in (_event(k) for k in keys) if e]
        plan = sub.plan if sub and sub.plan_id else None
        pack = self.packs.get(tenant.pk)
        shown = None
        if pack is not None:
            shown = pack.published_version
        stack = stacks[0] if stacks else None
        return {
            'id': tenant.pk,
            'org_name': tenant.org_name,
            'email': tenant.email,
            'slug': tenant.slug,
            'city': tenant.city,
            'country': tenant.country,
            'status': status,
            'chips': compute_chips(status=status, keys=keys, result=result, sub=sub,
                                   stacks=stacks, now=now),
            'plan': ({'id': plan.pk, 'code': plan.code, 'name': plan.name,
                      'price': money(sub.price), 'period_days': sub.period_days}
                     if plan else None),
            'balance': money(tenant.balance if result is None else result.balance),
            'next_renewal': next_renewal(sub, result, now=now),
            'tills': {
                'total': len(keys),
                'online': sum(bool(_event(k)) and heartbeat_health(_event(k).received_at, now=now)
                              == 'ONLINE' for k in keys),
                'quiet': sum(is_quiet(k, now=now, hours=quiet_hours) for k in keys),
                'revoked': sum(k.status == LicenseKey.Status.REVOKED for k in keys),
            },
            'last_seen_at': iso(max(seen)) if seen else None,
            'cloud': ({'id': stack.pk, 'health_status': stack_health(stack, now=now),
                       'api_domain': stack.api_domain} if stack else None),
            'brand': ({'pack_id': pack.pack_id,
                       'published_version': shown.version if shown else None,
                       'primary': ((shown.brand.get('colors') or {}).get('primary')
                                   if shown else None)}
                      if pack else None),
        }

    def tills(self, tenant):
        result = self.results[tenant.pk]
        return [till_data(k, now=self.now, billing=result) for k in self.keys.get(tenant.pk, [])]


def attention_rank(row):
    order = {chip: i for i, chip in enumerate(CHIP_ORDER)}
    return min(order.get(c, len(order)) for c in row['chips'])
