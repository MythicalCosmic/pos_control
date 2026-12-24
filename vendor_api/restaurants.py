"""Restaurants: portfolio, 360° page, profile, contacts, notes, messages,
«check now», and the fleet board (docs/API_V2.md §1)."""
import re
from collections import defaultdict

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from billing.models import PlanChangeRequest, Subscription, SubscriptionPlan
from billing.services.billing import bind_plan_to_subscription
from licenses.models import ControlEvent, LicenseKey
from tenants.models import Tenant, TenantContact, TenantNote
from tenants.portfolio import Portfolio, attention_rank, is_quiet, stack_health, till_data
from vendor_api.auth import data_response, error, idempotent, parse_json, vendor_auth
from vendor_api.common import audit
from vendor_api.helpers import (
    _field_error,
    _integer,
    _permission,
    _reject_unknown_fields,
    _valid_email,
)
from vendor_api.pagination import paginate_list
from vendor_api.serializers import (
    actor_data,
    control_event_data,
    iso,
    money,
    payment_data,
    plan_change_data,
    subscription_data,
    tenant_ref,
)

SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,38}[a-z0-9]$')
TZ_RE = re.compile(r'^[A-Za-z_]{1,32}(/[A-Za-z0-9_+-]{1,32}){0,2}$')
PROFILE_FIELDS = ('slug', 'city', 'country', 'time_zone', 'phone', 'address', 'update_channel')
CHIPS = ('OK', 'TILLS_OFFLINE', 'LICENCE_EXPIRING', 'EXPIRED', 'SUSPENDED', 'CLOUD_DOWN',
         'BALANCE_LOW')


def _tenants_qs():
    return Tenant.objects.select_related('subscription__plan')


def make_slug(name):
    value = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')[:40].strip('-')
    return value if len(value) >= 2 else ''


def unique_slug(base):
    if not base:
        return ''
    slug, n = base, 2
    while Tenant.objects.filter(slug=slug).exists():
        suffix = f'-{n}'
        slug = f'{base[:40 - len(suffix)]}{suffix}'
        n += 1
    return slug


def _profile_values(body, tenant=None):
    """Validated profile fields from a request body (only the keys sent)."""
    values, errors = {}, {}
    if 'org_name' in body:
        org = str(body.get('org_name') or '').strip()
        if not 1 <= len(org) <= 200:
            errors['org_name'] = 'Give the restaurant a name (up to 200 characters).'
        values['org_name'] = org
    if 'email' in body:
        email = str(body.get('email') or '').strip().lower()
        if not _valid_email(email):
            errors['email'] = 'Enter a valid email address.'
        values['email'] = email
    if 'notes' in body:
        values['notes'] = str(body.get('notes') or '')
    if 'slug' in body:
        slug = str(body.get('slug') or '').strip().lower()
        if slug and not SLUG_RE.match(slug):
            errors['slug'] = 'Use 2–40 lowercase letters, digits or dashes.'
        values['slug'] = slug
    if 'country' in body:
        country = str(body.get('country') or '').strip().upper()
        if country and not re.fullmatch(r'[A-Z]{2}', country):
            errors['country'] = 'Use a two-letter code like UZ or TR.'
        values['country'] = country
    if 'time_zone' in body:
        tz = str(body.get('time_zone') or '').strip()
        if tz and not TZ_RE.match(tz):
            errors['time_zone'] = 'Use an IANA name like Asia/Tashkent.'
        values['time_zone'] = tz
    for key, limit in (('city', 120), ('phone', 40), ('address', 255)):
        if key in body:
            value = str(body.get(key) or '').strip()
            if len(value) > limit:
                errors[key] = f'At most {limit} characters.'
            values[key] = value
    if 'update_channel' in body:
        channel = str(body.get('update_channel') or '').strip().lower()
        if channel and not SLUG_RE.match(channel):
            errors['update_channel'] = 'Use the channel name (letters, digits, dashes).'
        values['update_channel'] = channel
    return values, errors


def setup_steps(tenant, *, row, keys, stacks, codes, downloads, pack):
    return [
        {'key': 'restaurant', 'done': True},
        {'key': 'plan', 'done': bool(row['plan'])},
        {'key': 'brand', 'done': bool(pack and pack.published_version_id)},
        {'key': 'cloud', 'done': any(s.status == s.Status.READY for s in stacks)},
        {'key': 'install_code', 'done': bool(codes)},
        {'key': 'installer', 'done': bool(downloads)},
        {'key': 'first_till', 'done': any(getattr(k, '_latest_heartbeat', None) for k in keys)},
    ]


def contact_data(contact):
    return {
        'id': contact.pk, 'name': contact.name, 'role': contact.role, 'phone': contact.phone,
        'email': contact.email, 'telegram': contact.telegram, 'notes': contact.notes,
        'is_primary': contact.is_primary, 'created_at': iso(contact.created_at),
        'updated_at': iso(contact.updated_at),
    }


def note_data(note):
    return {'id': note.pk, 'body': note.body, 'pinned': note.pinned,
            'author': actor_data(note.author), 'created_at': iso(note.created_at),
            'updated_at': iso(note.updated_at)}


def restaurant_360(tenant):
    from brands.services import pack_summary
    from installs.models import InstallCode
    from installs.services import code_data
    from releases.models import Download
    from releases.services import download_data
    from servers.services import stack_data

    tenant = _tenants_qs().get(pk=tenant.pk)
    portfolio = Portfolio([tenant])
    row = portfolio.row(tenant)
    row.update({
        'notes': tenant.notes,
        'created_at': iso(tenant.created_at),
        'profile': {key: getattr(tenant, key) for key in PROFILE_FIELDS},
    })
    sub = getattr(tenant, 'subscription', None)
    sub_payload = subscription_data(sub) if sub else None
    keys = portfolio.keys.get(tenant.pk, [])
    stacks = portfolio.stacks.get(tenant.pk, [])
    pack = portfolio.packs.get(tenant.pk)
    codes = list(InstallCode.objects.filter(tenant=tenant)
                 .select_related('tenant', 'plan', 'brand_version__pack', 'created_by')
                 .prefetch_related('redemptions__license_key').order_by('-created_at')[:25])
    downloads = list(Download.objects.filter(tenant=tenant)
                     .select_related('tenant', 'release', 'engine_release', 'brand_version__pack',
                                     'created_by').order_by('-created_at')[:25])
    pending = (tenant.plan_change_requests
               .select_related('tenant', 'current_plan', 'requested_plan', 'decided_by')
               .filter(status=PlanChangeRequest.Status.PENDING).first())
    events = tenant.control_events.select_related('actor', 'tenant', 'license_key')[:25]
    payments = tenant.payments.select_related('tenant', 'actor')[:10]
    return {
        'restaurant': row,
        'subscription': sub_payload,
        'pending_plan_change': plan_change_data(pending) if pending else None,
        'tills': portfolio.tills(tenant),
        'cloud_stacks': [stack_data(s) for s in stacks],
        'brand': pack_summary(pack) if pack else None,
        'install_codes': [code_data(c) for c in codes],
        'downloads': [download_data(d) for d in downloads],
        'contacts': [contact_data(c) for c in tenant.contacts.all()],
        'notes': [note_data(n) for n in tenant.support_notes.select_related('author')],
        'activity': [control_event_data(e) for e in events],
        'payments': [payment_data(p) for p in payments],
        'setup': {'steps': setup_steps(tenant, row=row, keys=keys, stacks=stacks, codes=codes,
                                       downloads=downloads, pack=pack)},
    }


def _tenant_or_404(tenant_id):
    tenant = _tenants_qs().filter(pk=tenant_id).first()
    if tenant is None:
        return None, error('not_found', 'Restaurant not found.', 404)
    return tenant, None


# --- Portfolio --------------------------------------------------------------

@vendor_auth(methods={'GET', 'POST'})
def restaurants(request):
    if request.method == 'POST':
        denied = _permission(request, 'tenants_write')
        return denied or _create_restaurant(request)
    qs = _tenants_qs().order_by('org_name')
    q = request.GET.get('q', '').strip()
    if q:
        qs = qs.filter(Q(org_name__icontains=q) | Q(email__icontains=q) | Q(slug__icontains=q)
                       | Q(city__icontains=q))
    portfolio = Portfolio(qs)
    rows = [portfolio.row(t) for t in portfolio.tenants]
    chip = request.GET.get('chip', '').upper()
    if chip in CHIPS:
        rows = [r for r in rows if chip in r['chips']]
    sort = request.GET.get('sort', 'name')
    if sort == 'renewal':
        rows.sort(key=lambda r: (r['next_renewal'] is None,
                                 (r['next_renewal'] or {}).get('at') or ''))
    elif sort == 'attention':
        rows.sort(key=lambda r: (attention_rank(r), r['org_name'].lower()))
    return paginate_list(request, rows)


@idempotent
def _create_restaurant(request):
    body, err = parse_json(request)
    if err:
        return err
    allowed = {'org_name', 'email', 'notes', 'plan_id', *PROFILE_FIELDS}
    err = _reject_unknown_fields(body, allowed)
    if err:
        return err
    for required in ('org_name', 'email'):
        body.setdefault(required, '')
    values, errors = _profile_values(body)
    if errors:
        return error('validation_error', 'Validation failed.', 422, errors)
    plan = None
    if body.get('plan_id') not in (None, ''):
        plan_id, err = _integer(body['plan_id'], 'plan_id')
        if err:
            return err
        plan = SubscriptionPlan.objects.filter(pk=plan_id, is_active=True).first()
        if plan is None:
            return _field_error('plan_id', 'Unknown or retired plan.')
    if Tenant.objects.filter(email__iexact=values['email']).exists():
        return error('tenant_conflict', 'A restaurant with this email already exists.', 409)
    if values.get('slug'):
        if Tenant.objects.filter(slug=values['slug']).exists():
            return error('slug_conflict', 'Another restaurant already uses this short name.', 409)
    else:
        values['slug'] = unique_slug(make_slug(values['org_name']))
    try:
        with transaction.atomic():
            tenant = Tenant.objects.create(**values)
            if plan is not None:
                sub = Subscription(tenant=tenant)
                bind_plan_to_subscription(sub, plan)
                sub.save()
            audit(ControlEvent.Action.TENANT_CREATE, actor=request.user, tenant=tenant,
                  slug=tenant.slug, plan_id=plan.pk if plan else None)
    except IntegrityError:
        return error('tenant_conflict', 'A restaurant with this email or short name exists.', 409)
    return data_response(restaurant_360(tenant), status=201)


@vendor_auth(methods={'GET', 'PATCH'})
def restaurant_detail(request, tenant_id):
    tenant, err = _tenant_or_404(tenant_id)
    if err:
        return err
    if request.method == 'GET':
        return data_response(restaurant_360(tenant))
    denied = _permission(request, 'tenants_write')
    return denied or _update_restaurant(request, tenant)


@idempotent
def _update_restaurant(request, tenant):
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'org_name', 'email', 'notes', *PROFILE_FIELDS})
    if err:
        return err
    values, errors = _profile_values(body, tenant)
    if errors:
        return error('validation_error', 'Validation failed.', 422, errors)
    if 'email' in values and Tenant.objects.exclude(pk=tenant.pk).filter(
            email__iexact=values['email']).exists():
        return error('tenant_conflict', 'A restaurant with this email already exists.', 409)
    if values.get('slug') and Tenant.objects.exclude(pk=tenant.pk).filter(slug=values['slug']).exists():
        return error('slug_conflict', 'Another restaurant already uses this short name.', 409)
    before = {key: getattr(tenant, key) for key in values}
    for key, value in values.items():
        setattr(tenant, key, value)
    try:
        with transaction.atomic():
            tenant.save()
            changed = {k: {'from': before[k], 'to': v} for k, v in values.items()
                       if before[k] != v and k != 'notes'}
            audit(ControlEvent.Action.TENANT_UPDATE, actor=request.user, tenant=tenant,
                  changed=changed, notes_changed='notes' in values and before['notes'] != values['notes'])
    except IntegrityError:
        return error('tenant_conflict', 'A restaurant with this email or short name exists.', 409)
    return data_response(restaurant_360(tenant))


@vendor_auth(permission='subscriptions.write', methods={'POST'})
@idempotent
def restaurant_subscription(request, tenant_id):
    tenant, err = _tenant_or_404(tenant_id)
    if err:
        return err
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'plan_id'})
    if err:
        return err
    plan_id, err = _integer(body.get('plan_id'), 'plan_id')
    if err:
        return err
    plan = SubscriptionPlan.objects.filter(pk=plan_id, is_active=True).first()
    if plan is None:
        return _field_error('plan_id', 'Unknown or retired plan.')
    with transaction.atomic():
        sub = Subscription.objects.select_for_update().filter(tenant=tenant).first() \
            or Subscription(tenant=tenant)
        previous = sub.plan_id
        bind_plan_to_subscription(sub, plan)
        sub.save()
        audit(ControlEvent.Action.SUBSCRIPTION_BIND, actor=request.user, tenant=tenant,
              plan_id=plan.pk, previous_plan_id=previous)
    return data_response(restaurant_360(tenant))


# --- Contacts and notes --------------------------------------------------------

CONTACT_FIELDS = ('name', 'role', 'phone', 'email', 'telegram', 'notes', 'is_primary')


def _contact_values(body, *, partial):
    values, errors = {}, {}
    if 'name' in body or not partial:
        name = str(body.get('name') or '').strip()
        if not 1 <= len(name) <= 120:
            errors['name'] = 'Give the contact a name.'
        values['name'] = name
    if 'role' in body:
        if body['role'] not in TenantContact.Role.values:
            errors['role'] = 'Use owner, manager, accountant, technician or other.'
        values['role'] = body['role']
    for key, limit in (('phone', 40), ('telegram', 64), ('notes', 500)):
        if key in body:
            value = str(body.get(key) or '').strip()
            if len(value) > limit:
                errors[key] = f'At most {limit} characters.'
            values[key] = value
    if 'email' in body:
        email = str(body.get('email') or '').strip().lower()
        if email and not _valid_email(email):
            errors['email'] = 'Enter a valid email address.'
        values['email'] = email
    if 'is_primary' in body:
        if not isinstance(body['is_primary'], bool):
            errors['is_primary'] = 'Enter true or false.'
        values['is_primary'] = body['is_primary']
    return values, errors


@vendor_auth(methods={'GET', 'POST'})
def restaurant_contacts(request, tenant_id):
    tenant, err = _tenant_or_404(tenant_id)
    if err:
        return err
    if request.method == 'GET':
        return data_response([contact_data(c) for c in tenant.contacts.all()])
    denied = _permission(request, 'tenants_write')
    return denied or _create_contact(request, tenant)


@idempotent
def _create_contact(request, tenant):
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, set(CONTACT_FIELDS))
    if err:
        return err
    values, errors = _contact_values(body, partial=False)
    if errors:
        return error('validation_error', 'Validation failed.', 422, errors)
    with transaction.atomic():
        if values.get('is_primary'):
            tenant.contacts.update(is_primary=False)
        contact = TenantContact.objects.create(tenant=tenant, **values)
        audit(ControlEvent.Action.CONTACT_CHANGE, actor=request.user, tenant=tenant,
              change='create', contact_id=contact.pk, name=contact.name)
    return data_response(contact_data(contact), status=201)


@vendor_auth(methods={'PATCH', 'DELETE'})
@idempotent
def restaurant_contact_detail(request, tenant_id, contact_id):
    denied = _permission(request, 'tenants_write')
    if denied:
        return denied
    contact = TenantContact.objects.select_related('tenant').filter(pk=contact_id,
                                                                   tenant_id=tenant_id).first()
    if contact is None:
        return error('not_found', 'Contact not found.', 404)
    if request.method == 'DELETE':
        audit(ControlEvent.Action.CONTACT_CHANGE, actor=request.user, tenant=contact.tenant,
              change='delete', contact_id=contact.pk, name=contact.name)
        contact.delete()
        return data_response({'deleted': True})
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, set(CONTACT_FIELDS))
    if err:
        return err
    values, errors = _contact_values(body, partial=True)
    if errors:
        return error('validation_error', 'Validation failed.', 422, errors)
    with transaction.atomic():
        if values.get('is_primary'):
            contact.tenant.contacts.exclude(pk=contact.pk).update(is_primary=False)
        for key, value in values.items():
            setattr(contact, key, value)
        contact.save()
        audit(ControlEvent.Action.CONTACT_CHANGE, actor=request.user, tenant=contact.tenant,
              change='update', contact_id=contact.pk, fields=sorted(values))
    return data_response(contact_data(contact))


@vendor_auth(methods={'GET', 'POST'})
def restaurant_notes(request, tenant_id):
    tenant, err = _tenant_or_404(tenant_id)
    if err:
        return err
    if request.method == 'GET':
        return data_response([note_data(n) for n in tenant.support_notes.select_related('author')])
    denied = _permission(request, 'tenants_write')
    return denied or _create_note(request, tenant)


@idempotent
def _create_note(request, tenant):
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'body', 'pinned'})
    if err:
        return err
    text = str(body.get('body') or '').strip()
    if not 1 <= len(text) <= 5000:
        return _field_error('body', 'Write the note (up to 5000 characters).')
    pinned = body.get('pinned', False)
    if not isinstance(pinned, bool):
        return _field_error('pinned', 'Enter true or false.')
    note = TenantNote.objects.create(tenant=tenant, body=text, pinned=pinned, author=request.user)
    audit(ControlEvent.Action.NOTE_CHANGE, actor=request.user, tenant=tenant, change='create',
          note_id=note.pk)
    return data_response(note_data(note), status=201)


@vendor_auth(methods={'PATCH', 'DELETE'})
@idempotent
def restaurant_note_detail(request, tenant_id, note_id):
    denied = _permission(request, 'tenants_write')
    if denied:
        return denied
    note = TenantNote.objects.select_related('tenant', 'author').filter(pk=note_id,
                                                                       tenant_id=tenant_id).first()
    if note is None:
        return error('not_found', 'Note not found.', 404)
    if request.method == 'DELETE':
        audit(ControlEvent.Action.NOTE_CHANGE, actor=request.user, tenant=note.tenant,
              change='delete', note_id=note.pk)
        note.delete()
        return data_response({'deleted': True})
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'body', 'pinned'})
    if err:
        return err
    if 'body' in body:
        text = str(body.get('body') or '').strip()
        if not 1 <= len(text) <= 5000:
            return _field_error('body', 'Write the note (up to 5000 characters).')
        note.body = text
    if 'pinned' in body:
        if not isinstance(body['pinned'], bool):
            return _field_error('pinned', 'Enter true or false.')
        note.pinned = body['pinned']
    note.save()
    audit(ControlEvent.Action.NOTE_CHANGE, actor=request.user, tenant=note.tenant,
          change='update', note_id=note.pk)
    return data_response(note_data(note))


# --- Messages and «check now» ----------------------------------------------------

@vendor_auth(permission='licenses.control', methods={'POST', 'DELETE'})
@idempotent
def restaurant_message(request, tenant_id):
    if request.method == 'DELETE':
        message = ''
    else:
        body, err = parse_json(request)
        if err:
            return err
        err = _reject_unknown_fields(body, {'message'})
        if err:
            return err
        message = body.get('message') or ''
        if not isinstance(message, str) or len(message.strip()) > 500:
            return _field_error('message', 'Must be a string of 500 characters or fewer.')
        message = message.strip()
    with transaction.atomic():
        tenant = Tenant.objects.select_for_update().filter(pk=tenant_id).first()
        if tenant is None:
            return error('not_found', 'Restaurant not found.', 404)
        keys = list(LicenseKey.objects.select_for_update().filter(tenant=tenant).exclude(
            status=LicenseKey.Status.REVOKED))
        events = []
        for key in keys:
            old = key.message
            key.message = message
            key.save(update_fields=['message'])
            events.append(audit(ControlEvent.Action.SET_MESSAGE, actor=request.user, tenant=tenant,
                                license_key=key, old=old, new=message, scope='tenant'))
    return data_response({'affected_license_count': len(keys),
                          'control_event_ids': [e.pk for e in events]})


def _check_now(request, keys, tenant):
    now = timezone.now()
    with transaction.atomic():
        ids = [k.pk for k in keys]
        LicenseKey.objects.filter(pk__in=ids).update(check_now_at=now)
        for key in keys:
            audit(ControlEvent.Action.CHECK_NOW, actor=request.user, tenant=tenant, license_key=key)
    return data_response({'affected_license_count': len(keys), 'requested_at': iso(now)})


@vendor_auth(permission='licenses.control', methods={'POST'})
@idempotent
def restaurant_check_now(request, tenant_id):
    tenant, err = _tenant_or_404(tenant_id)
    if err:
        return err
    keys = list(LicenseKey.objects.filter(tenant=tenant).exclude(status=LicenseKey.Status.REVOKED))
    return _check_now(request, keys, tenant)


@vendor_auth(permission='licenses.control', methods={'POST'})
@idempotent
def license_check_now(request, license_id):
    key = LicenseKey.objects.select_related('tenant').filter(pk=license_id).first()
    if key is None:
        return error('not_found', 'License not found.', 404)
    if key.status == LicenseKey.Status.REVOKED:
        return error('license_revoked', 'A revoked license cannot be asked to check.', 409)
    return _check_now(request, [key], key.tenant)


# --- Fleet board -------------------------------------------------------------------

@vendor_auth(methods={'GET'})
def fleet(request):
    from servers.models import CloudStack
    from servers.services import stack_data

    quiet_hours, err = _integer(request.GET.get('quiet_hours', settings.FLEET_QUIET_HOURS),
                                'quiet_hours', minimum=1, maximum=24 * 60)
    if err:
        return err
    expiring_days, err = _integer(request.GET.get('expiring_days', settings.FLEET_EXPIRING_DAYS),
                                  'expiring_days', minimum=1, maximum=365)
    if err:
        return err
    portfolio = Portfolio(_tenants_qs().order_by('org_name'))
    now = portfolio.now
    quiet, versions, till_versions, expiring = [], defaultdict(set), defaultdict(set), []
    counts = defaultdict(int)
    tenant_by_id = {t.pk: t for t in portfolio.tenants}
    for tenant in portfolio.tenants:
        result = portfolio.results[tenant.pk]
        for key in portfolio.keys.get(tenant.pk, []):
            if key.status == LicenseKey.Status.REVOKED:
                continue
            counts['tills_total'] += 1
            data = till_data(key, now=now, billing=result)
            heartbeat = data.get('last_heartbeat')
            if heartbeat and heartbeat['health'] == 'ONLINE':
                counts['tills_online'] += 1
            if is_quiet(key, now=now, hours=quiet_hours):
                counts['tills_quiet'] += 1
                quiet.append({'till': data, 'tenant': tenant_ref(tenant),
                              'hours_quiet': data['hours_quiet']})
            if heartbeat:
                versions[heartbeat.get('engine_version') or heartbeat['client_version'] or '?'].add(tenant.pk)
                if heartbeat.get('till_version'):
                    till_versions[heartbeat['till_version']].add(tenant.pk)
        sub = getattr(tenant, 'subscription', None)
        if (sub and sub.status == sub.Status.ACTIVE and result.locks_at and result.next_charge
                and not result.covered
                and (result.locks_at - now).total_seconds() <= expiring_days * 86400):
            counts['licences_expiring'] += 1
            seconds = (result.locks_at - now).total_seconds()
            expiring.append({
                'tenant': tenant_ref(tenant), 'plan': sub.plan.name if sub.plan_id else None,
                'paid_through': iso(result.paid_through), 'locks_at': iso(result.locks_at),
                'days_left': max(0, int(seconds // 86400)), 'balance': money(result.balance),
                'amount': money(result.next_charge), 'covered': result.covered,
                'locked': result.status == 'EXPIRED',
            })
    quiet.sort(key=lambda item: -(item['hours_quiet'] or 1e9))
    expiring.sort(key=lambda item: item['locks_at'] or '')

    def spread(table):
        rows = [{'version': v, 'count': len(ids),
                 'tenants': [tenant_ref(tenant_by_id[i]) for i in sorted(ids)]}
                for v, ids in table.items()]
        return sorted(rows, key=lambda r: [int(p) if p.isdigit() else -1
                                           for p in r['version'].split('.')], reverse=True)

    stacks = list(CloudStack.objects.select_related('tenant', 'server').order_by('slug'))
    stack_rows = [stack_data(s, now=now) for s in stacks]
    max_age = settings.FLEET_BACKUP_MAX_AGE_HOURS
    old_backups = []
    for stack, data in zip(stacks, stack_rows):
        health = stack_health(stack, now=now)
        counts['stacks_total'] += 1
        if health == 'down':
            counts['stacks_down'] += 1
        elif health == 'slow':
            counts['stacks_slow'] += 1
        if stack.status == stack.Status.READY and (
                stack.last_backup_at is None
                or (now - stack.last_backup_at).total_seconds() > max_age * 3600):
            counts['backups_old'] += 1
            old_backups.append(data)
    for key in ('tills_total', 'tills_online', 'tills_quiet', 'licences_expiring', 'stacks_total',
                'stacks_down', 'stacks_slow', 'backups_old'):
        counts.setdefault(key, 0)
    return data_response({
        'generated_at': iso(now),
        'thresholds': {'quiet_hours': quiet_hours, 'expiring_days': expiring_days,
                       'backup_max_age_hours': max_age, 'slow_ms': settings.FLEET_SLOW_MS,
                       'renew_ahead_days': settings.BILLING_RENEW_AHEAD_DAYS},
        'counts': dict(counts),
        'quiet_tills': quiet,
        'versions': spread(versions),
        'till_versions': spread(till_versions),
        'expiring': expiring,
        'stacks': stack_rows,
        'backups_old': old_backups,
    })
