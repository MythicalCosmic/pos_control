"""Install codes: create, show, serialize, and the QR picture."""
import base64
import io
from datetime import timedelta

import segno
from django.conf import settings
from django.utils import timezone

from brands import packer
from installs.models import InstallCode, code_digest, generate_code, normalize_code
from vendor_api.secretbox import seal, unseal
from vendor_api.serializers import actor_data, iso, tenant_ref


class CodeError(Exception):
    def __init__(self, field, message):
        super().__init__(message)
        self.field, self.message = field, message


def qr_data_uri(text):
    """The code as a QR (SVG data URI): a 2D barcode scanner at the till types it."""
    buf = io.BytesIO()
    segno.make(text, error='m', micro=False).save(buf, kind='svg', scale=8, border=2,
                                                  dark='#1a201c', light='#ffffff')
    return 'data:image/svg+xml;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')


def default_region(tenant, brand_version=None):
    """Region a code carries: the brand pack's, else the restaurant's country
    preset (with its own time zone), else Uzbekistan."""
    if brand_version is not None:
        region = (brand_version.brand or {}).get('region') or {}
        if region.get('country'):
            return {
                'country': region.get('country', ''),
                'time_zone': region.get('time_zone', ''),
                'language': region.get('language', ''),
                'currency': (region.get('currency') or {}).get('code', ''),
            }
    preset = packer.REGION_PRESETS.get((tenant.country or '').upper(),
                                       packer.REGION_PRESETS['UZ'])['region']
    return {
        'country': (tenant.country or preset['country']).upper(),
        'time_zone': tenant.time_zone or preset['time_zone'],
        'language': preset['language'],
        'currency': preset['currency']['code'],
    }


def clean_region(value):
    if value in (None, ''):
        return None
    if not isinstance(value, dict):
        raise CodeError('region', 'region must be an object.')
    region = {}
    for key, limit in (('country', 2), ('time_zone', 64), ('language', 5), ('currency', 3)):
        item = value.get(key, '')
        if not isinstance(item, str) or len(item) > limit:
            raise CodeError('region', f'region.{key} must be a short text.')
        region[key] = item.strip()
    if region['country'] and len(region['country']) != 2:
        raise CodeError('region', 'region.country must be two letters (UZ, TR…).')
    region['country'] = region['country'].upper()
    region['currency'] = region['currency'].upper()
    if region['language'] and region['language'] not in packer.LANGUAGES:
        raise CodeError('region', 'region.language must be uz, ru, en or tr.')
    return region


def create_code(*, tenant, role, user, max_uses=1, expires_in_hours=None, plan=None,
                cloud=None, region=None, brand_version=None, label=''):
    """A new code; returns (InstallCode, cleartext code)."""
    hours = expires_in_hours or settings.INSTALL_CODE_DEFAULT_HOURS
    cleartext = generate_code()
    while InstallCode.objects.filter(code_hash=code_digest(cleartext)).exists():
        cleartext = generate_code()  # 60 bits: practically never loops
    code = InstallCode(
        tenant=tenant, role=role, code_hash=code_digest(cleartext),
        code_hint=normalize_code(cleartext)[-4:], label=label[:120],
        max_uses=max_uses, expires_at=timezone.now() + timedelta(hours=hours),
        created_by=user if getattr(user, 'is_authenticated', False) else None,
    )
    code.code_sealed = seal(cleartext, purpose=code.code_purpose)
    if role == InstallCode.Role.MAIN:
        code.plan = plan
        if cloud:
            stack = cloud.get('stack')
            if stack is not None:
                code.cloud_stack = stack
                code.sync_url = stack.sync_url
                code.branch_id = stack.branch_id
                token = unseal(stack.branch_token_sealed, purpose=stack.seal_purpose('branch_token'))
            else:
                code.sync_url = cloud.get('sync_url', '')
                code.branch_id = cloud.get('branch_id', '')
                token = cloud.get('branch_token', '')
            code.branch_token_sealed = seal(token, purpose=code.branch_token_purpose)
    code.brand_version = brand_version
    code.region = region or default_region(tenant, brand_version)
    code.save()
    return code, cleartext


def reveal_code(code):
    return unseal(code.code_sealed, purpose=code.code_purpose)


def branch_token(code):
    return unseal(code.branch_token_sealed, purpose=code.branch_token_purpose)


def redemption_data(row):
    return {
        'id': row.pk,
        'role': row.role,
        'hostname': row.hostname,
        'fingerprint': row.fingerprint,
        'engine_version': row.engine_version,
        'till_version': row.till_version,
        'ip': row.ip,
        'license': ({'id': row.license_key_id, 'key_prefix': row.license_key.key_prefix}
                    if row.license_key_id else None),
        'created_at': iso(row.created_at),
    }


def code_data(code, *, now=None):
    from brands.services import version_ref
    has_cloud = bool(code.sync_url or code.branch_id or code.branch_token_sealed)
    return {
        'id': code.pk,
        'tenant': tenant_ref(code.tenant),
        'role': code.role,
        'state': code.state(now=now),
        'code_hint': f'…{code.code_hint}',
        'max_uses': code.max_uses,
        'use_count': code.use_count,
        'expires_at': iso(code.expires_at),
        'plan': {'id': code.plan_id, 'name': code.plan.name} if code.plan_id else None,
        'cloud': ({'sync_url': code.sync_url, 'branch_id': code.branch_id,
                   'has_branch_token': bool(code.branch_token_sealed),
                   'stack_id': code.cloud_stack_id} if has_cloud else None),
        'region': code.region,
        'brand_version': version_ref(code.brand_version),
        'label': code.label,
        'created_by': actor_data(code.created_by),
        'created_at': iso(code.created_at),
        'revoked_at': iso(code.revoked_at),
        'redemptions': [redemption_data(r) for r in code.redemptions.all()],
    }
