"""Public install endpoints the engine calls (CONTROL_CENTER_V2.md §3).

``POST /api/v1/install/redeem`` registers an install for the code's restaurant
(the same licence rules as /api/v1/register, without an emailed invite) and
answers everything a fresh till needs. ``GET /api/v1/install/brand/<token>``
serves the brand pack once (a small retry budget for a broken transfer).
"""
import json
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from billing.models import Subscription
from billing.services.billing import bind_plan_to_subscription, resolve
from installs.models import (
    BrandDownloadToken,
    InstallCode,
    InstallRedemption,
    RedeemAttempt,
    code_digest,
    normalize_code,
)
from installs.services import branch_token
from licenses.models import ControlEvent, LicenseKey
from licenses.views import _client_ip
from tenants.models import Tenant
from vendor_api.common import audit, bytes_download, public_url
from vendor_api.secretbox import digest, token


logger = logging.getLogger(__name__)
MAX_BODY_BYTES = 8 * 1024
BRAND_TOKEN_HOURS = 1


def _answer(status, code, message, **extra):
    body = {'success': False, 'code': code, 'message': message}
    body.update(extra)
    response = JsonResponse(body, status=status)
    response['Cache-Control'] = 'no-store'
    return response


def _rate_limited(ip):
    if ip is None:
        return False
    since = timezone.now() - timedelta(seconds=settings.INSTALL_REDEEM_WINDOW_SECONDS)
    failures = RedeemAttempt.objects.filter(
        ip=ip, success=False, created_at__gte=since,
    ).exclude(outcome='RATE_LIMITED').count()
    return failures >= settings.INSTALL_REDEEM_MAX_FAILURES


def _text(value, limit):
    return str(value or '').strip()[:limit]


def _iso(value):
    return value.isoformat() if value else None


@csrf_exempt
@require_POST
def redeem(request):
    ip = _client_ip(request)
    if _rate_limited(ip):
        RedeemAttempt.objects.create(ip=ip, success=False, outcome='RATE_LIMITED')
        response = _answer(429, 'RATE_LIMITED',
                           'Too many wrong install codes from this network. Wait and try again.')
        response['Retry-After'] = str(settings.INSTALL_REDEEM_WINDOW_SECONDS)
        return response
    if len(request.body) > MAX_BODY_BYTES:
        return _answer(413, 'BODY_TOO_LARGE', 'Request body too large.')
    try:
        data = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return _answer(400, 'INVALID_JSON', 'Request body must be JSON.')
    if not isinstance(data, dict):
        return _answer(400, 'INVALID_JSON', 'Request body must be a JSON object.')
    typed = normalize_code(data.get('code'))
    role = str(data.get('role') or '').strip().lower()
    machine = data.get('machine') if isinstance(data.get('machine'), dict) else {}
    errors = {}
    if len(typed) != 12:
        errors['code'] = 'Type the 12-character install code (XXXX-XXXX-XXXX).'
    if role not in InstallCode.Role.values:
        errors['role'] = 'role must be main or terminal.'
    if errors:
        RedeemAttempt.objects.create(ip=ip, success=False, code_hint=typed[-4:],
                                     outcome='VALIDATION')
        return _answer(422, 'validation_error', 'Validation failed.', errors=errors)

    hostname = _text(machine.get('hostname'), 120)
    now = timezone.now()
    with transaction.atomic():
        code = (InstallCode.objects.select_for_update(of=('self',))
                .select_related('plan', 'brand_version__pack')
                .filter(code_hash=code_digest(typed)).first())
        failure = None
        if code is None:
            failure = (404, 'INSTALL_CODE_UNKNOWN', 'This install code does not exist. Check it and try again.')
        else:
            state = code.state(now=now)
            if state == InstallCode.State.USED:
                failure = (410, 'INSTALL_CODE_USED', 'This install code was already used.')
            elif state == InstallCode.State.REVOKED:
                failure = (410, 'INSTALL_CODE_EXPIRED', 'This install code was cancelled.')
            elif state == InstallCode.State.EXPIRED:
                failure = (410, 'INSTALL_CODE_EXPIRED', 'This install code has expired.')
            elif code.role != role:
                label = 'main till' if code.role == 'main' else 'terminal'
                failure = (409, 'INSTALL_CODE_ROLE', f'This code is for a {label}.')
        if failure:
            status, error_code, message = failure
            RedeemAttempt.objects.create(ip=ip, success=False, code_hint=typed[-4:],
                                         outcome=error_code)
            return _answer(status, error_code, message)

        # The tenant lock is the one the kill switch and /register take, so a
        # suspend cannot race a new install in.
        tenant = Tenant.objects.select_for_update().get(pk=code.tenant_id)
        license_payload = None
        cloud_payload = None
        key_row = None
        if role == InstallCode.Role.MAIN:
            key_row, cleartext = LicenseKey.issue(
                tenant, notes=f'Install code …{code.code_hint}' + (f' · {hostname}' if hostname else ''),
            )
            key_row.label = hostname or (code.label or 'Main till')
            key_row.role = 'main'
            fields = ['label', 'role']
            if LicenseKey.objects.filter(tenant=tenant, status=LicenseKey.Status.SUSPENDED).exists():
                key_row.status = LicenseKey.Status.SUSPENDED
                fields.append('status')
            key_row.save(update_fields=fields)
            sub, created = Subscription.objects.get_or_create(tenant=tenant)
            if code.plan is not None and (created or sub.plan_id is None):
                bind_plan_to_subscription(sub, code.plan)
                sub.save()
            sub.refresh_from_db()
            billing = resolve(tenant, now=now, charge=False)
            license_payload = {
                'key': cleartext,
                'status': (LicenseKey.Status.SUSPENDED
                           if key_row.status == LicenseKey.Status.SUSPENDED else billing.status),
                'plan': sub.plan.name if sub.plan_id else None,
                'paid_through': _iso(billing.paid_through),
                'expires_at': _iso(billing.locks_at),
            }
            if code.sync_url or code.branch_id:
                cloud_payload = {
                    'sync_url': code.sync_url,
                    'branch_id': code.branch_id,
                    'branch_token': branch_token(code),
                }
        code.use_count += 1
        code.save(update_fields=['use_count'])
        redemption = InstallRedemption.objects.create(
            code=code, license_key=key_row, role=role, hostname=hostname,
            fingerprint=_text(machine.get('fingerprint'), 128),
            engine_version=_text(machine.get('engine_version'), 40),
            till_version=_text(machine.get('till_version'), 40), ip=ip,
        )
        brand_payload = None
        version = code.brand_version
        if version is not None and version.archive:
            raw = token(24)
            BrandDownloadToken.objects.create(
                token_hash=digest(raw), version=version, redemption=redemption,
                expires_at=now + timedelta(hours=BRAND_TOKEN_HOURS),
            )
            brand_payload = {
                'url': public_url(request, f'/api/v1/install/brand/{raw}.alphabrand'),
                'sha256': version.archive_sha256,
                'version': version.version,
                'id': version.pack.pack_id,
            }
        RedeemAttempt.objects.create(ip=ip, success=True, code_hint=code.code_hint,
                                     outcome='OK')
        audit(ControlEvent.Action.INSTALL_CODE_REDEEM, tenant=tenant, license_key=key_row,
              install_code_id=code.pk, redemption_id=redemption.pk, role=role,
              hostname=hostname, ip=ip, engine_version=redemption.engine_version,
              till_version=redemption.till_version)

    region = dict(code.region or {})
    response = JsonResponse({'success': True, 'data': {
        'server_now': now.isoformat(),
        'tenant': {'id': tenant.pk, 'name': tenant.org_name},
        'license': license_payload,
        'cloud': cloud_payload,
        'region': {k: region.get(k, '') for k in ('time_zone', 'language', 'currency', 'country')},
        'brand_pack': brand_payload,
    }})
    response['Cache-Control'] = 'no-store'
    return response


@require_GET
def brand_download(request, raw_token):
    with transaction.atomic():
        row = (BrandDownloadToken.objects.select_for_update(of=('self',))
               .select_related('version__pack').filter(token_hash=digest(raw_token)).first())
        if row is None:
            return _answer(404, 'BRAND_LINK_UNKNOWN', 'This brand pack link is not valid.')
        now = timezone.now()
        if row.expires_at <= now or row.download_count >= row.max_downloads:
            return _answer(410, 'BRAND_LINK_EXPIRED', 'This brand pack link has expired.')
        row.download_count += 1
        row.last_download_at = now
        row.save(update_fields=['download_count', 'last_download_at'])
        version = row.version
    return bytes_download(version.archive, f'{version.pack.pack_id}-v{version.version}.alphabrand',
                          content_type='application/zip')
