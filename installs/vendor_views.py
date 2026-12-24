"""Install codes vendor API (docs/API_V2.md §3)."""
import re

from django.db import transaction
from django.utils import timezone

from billing.models import SubscriptionPlan
from brands.models import BrandPack
from installs.models import InstallCode
from installs.services import CodeError, clean_region, code_data, create_code, qr_data_uri, reveal_code
from licenses.models import ControlEvent
from servers.models import CloudStack
from servers.services import BRANCH_RE
from tenants.models import Tenant
from vendor_api.auth import data_response, error, idempotent, parse_json, vendor_auth
from vendor_api.common import audit
from vendor_api.helpers import _field_error, _integer, _permission, _query_id, _reject_unknown_fields
from vendor_api.pagination import paginate

FIELDS = {'tenant_id', 'role', 'max_uses', 'expires_in_hours', 'plan_id', 'cloud', 'region',
          'brand_version', 'label'}


def _queryset():
    return InstallCode.objects.select_related(
        'tenant', 'plan', 'brand_version__pack', 'created_by',
    ).prefetch_related('redemptions__license_key')


@vendor_auth(methods={'GET', 'POST'})
def install_codes(request):
    if request.method == 'POST':
        denied = _permission(request, 'installs_manage')
        return denied or _create(request)
    qs = _queryset()
    tenant_id, err = _query_id(request, 'tenant')
    if err:
        return err
    if tenant_id is not None:
        qs = qs.filter(tenant_id=tenant_id)
    state = request.GET.get('state', '').upper()
    now = timezone.now()
    if state == 'ACTIVE':
        qs = qs.filter(revoked_at__isnull=True, expires_at__gt=now)
        rows = [c for c in qs if c.state(now=now) == 'ACTIVE']
        from vendor_api.pagination import paginate_list
        return paginate_list(request, rows, lambda c: code_data(c, now=now))
    if state == 'REVOKED':
        qs = qs.filter(revoked_at__isnull=False)
    return paginate(request, qs.order_by('-created_at'), lambda c: code_data(c, now=now))


@idempotent
def _create(request):
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, FIELDS)
    if err:
        return err
    tenant_id, err = _integer(body.get('tenant_id'), 'tenant_id')
    if err:
        return err
    tenant = Tenant.objects.filter(pk=tenant_id).first()
    if tenant is None:
        return _field_error('tenant_id', 'Restaurant not found.')
    role = body.get('role') or 'main'
    if role not in InstallCode.Role.values:
        return _field_error('role', 'Use main or terminal.')
    max_uses, err = _integer(body.get('max_uses', 1), 'max_uses', minimum=1, maximum=50)
    if err:
        return err
    hours, err = _integer(body.get('expires_in_hours', 72), 'expires_in_hours',
                          minimum=1, maximum=24 * 30)
    if err:
        return err
    plan = None
    if role == 'main' and body.get('plan_id') not in (None, ''):
        plan_id, err = _integer(body['plan_id'], 'plan_id')
        if err:
            return err
        plan = SubscriptionPlan.objects.filter(pk=plan_id, is_active=True).first()
        if plan is None:
            return _field_error('plan_id', 'Unknown or retired plan.')
    cloud = None
    raw_cloud = body.get('cloud')
    if role == 'main' and raw_cloud:
        if not isinstance(raw_cloud, dict):
            return _field_error('cloud', 'cloud must be an object.')
        if raw_cloud.get('stack_id') not in (None, ''):
            stack_id, err = _integer(raw_cloud['stack_id'], 'cloud')
            if err:
                return err
            stack = CloudStack.objects.filter(pk=stack_id, tenant=tenant).first()
            if stack is None:
                return _field_error('cloud', "That cloud stack is not this restaurant's.")
            cloud = {'stack': stack}
        else:
            values = {}
            for key, limit in (('sync_url', 300), ('branch_id', 120), ('branch_token', 256)):
                value = raw_cloud.get(key, '')
                if not isinstance(value, str) or len(value) > limit:
                    return _field_error('cloud', f'cloud.{key} must be a short text.')
                values[key] = value.strip()
            if values['sync_url'] and not values['sync_url'].startswith(('https://', 'http://')):
                return _field_error('cloud', 'cloud.sync_url must start with https://.')
            if not values['sync_url'] or not values['branch_id']:
                return _field_error('cloud', 'Give the sync address and the branch id (or pick a stack).')
            # The engine refuses anything else (alpha_pos_local desktop/install_code.py).
            if not BRANCH_RE.match(values['branch_id']):
                return _field_error('cloud', 'cloud.branch_id: up to 64 letters, digits, . : _ -')
            if values['branch_token'] and not re.fullmatch(r'[\x21-\x7e]{8,256}', values['branch_token']):
                return _field_error('cloud', 'cloud.branch_token: 8–256 visible characters, no spaces.')
            cloud = values
    try:
        region = clean_region(body.get('region'))
    except CodeError as exc:
        return _field_error(exc.field, exc.message)
    pack = BrandPack.objects.filter(tenant=tenant).select_related('published_version').first()
    version = pack.published_version if pack else None
    raw_version = body.get('brand_version')
    if raw_version is False:
        version = None  # explicitly no brand pack: the till keeps its kit
    elif raw_version not in (None, ''):
        number, err = _integer(raw_version, 'brand_version')
        if err:
            return err
        version = pack.versions.filter(version=number).first() if pack else None
        if version is None:
            return _field_error('brand_version', "That brand version is not this restaurant's.")
    if version is None and pack is not None and raw_version is not False:
        version = pack.versions.order_by('-version').first()
    label = body.get('label') or ''
    if not isinstance(label, str):
        return _field_error('label', 'label must be text.')
    with transaction.atomic():
        code, cleartext = create_code(
            tenant=tenant, role=role, user=request.user, max_uses=max_uses,
            expires_in_hours=hours, plan=plan, cloud=cloud, region=region,
            brand_version=version, label=label.strip(),
        )
        audit(ControlEvent.Action.INSTALL_CODE_CREATE, actor=request.user, tenant=tenant,
              install_code_id=code.pk, role=role, max_uses=max_uses, expires_in_hours=hours,
              has_cloud=bool(cloud), brand_version=version.version if version else None)
    data = code_data(_queryset().get(pk=code.pk))
    data.update({'code': cleartext, 'qr_svg': qr_data_uri(cleartext)})
    return data_response(data, status=201)


@vendor_auth(methods={'GET'})
def install_code_detail(request, code_id):
    code = _queryset().filter(pk=code_id).first()
    if code is None:
        return error('not_found', 'Install code not found.', 404)
    return data_response(code_data(code))


@vendor_auth(permission='installs.manage', methods={'POST'})
@idempotent
def install_code_reveal(request, code_id):
    code = InstallCode.objects.select_related('tenant').filter(pk=code_id).first()
    if code is None:
        return error('not_found', 'Install code not found.', 404)
    if code.state() != InstallCode.State.ACTIVE:
        return error('install_code_inactive', 'Only an active code can be shown again.', 409)
    cleartext = reveal_code(code)
    audit(ControlEvent.Action.INSTALL_CODE_REVEAL, actor=request.user, tenant=code.tenant,
          install_code_id=code.pk)
    return data_response({'code': cleartext, 'qr_svg': qr_data_uri(cleartext)})


@vendor_auth(permission='installs.manage', methods={'POST'})
@idempotent
def install_code_revoke(request, code_id):
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'reason'})
    if err:
        return err
    reason = body.get('reason') or ''
    if not isinstance(reason, str) or len(reason) > 500:
        return _field_error('reason', 'Must be a string of 500 characters or fewer.')
    with transaction.atomic():
        code = InstallCode.objects.select_for_update().filter(pk=code_id).first()
        if code is None:
            return error('not_found', 'Install code not found.', 404)
        if code.revoked_at:
            return error('install_code_revoked', 'This code is already revoked.', 409)
        code.revoked_at = timezone.now()
        code.revoked_by = request.user
        code.save(update_fields=['revoked_at', 'revoked_by'])
        audit(ControlEvent.Action.INSTALL_CODE_REVOKE, actor=request.user,
              tenant=code.tenant, install_code_id=code.pk, reason=reason.strip())
    return data_response(code_data(_queryset().get(pk=code.pk)))
