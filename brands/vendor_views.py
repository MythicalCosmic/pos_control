"""Brand Studio vendor API (docs/API_V2.md §4)."""
import json

from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import Http404

from brands import packer
from brands.models import BrandAsset, BrandPack, BrandPackVersion
from brands.services import (
    UPLOAD_FIELDS,
    BrandInvalid,
    pack_summary,
    publish,
    render_snapshots,
    save_version,
    slugify_pack_id,
    snapshots_dir,
    version_data,
)
from licenses.models import ControlEvent
from tenants.models import Tenant
from vendor_api.auth import data_response, error, idempotent, parse_json, vendor_auth
from vendor_api.common import audit, bytes_download, file_download
from vendor_api.helpers import _field_error, _integer, _permission, _query_id, _reject_unknown_fields
from vendor_api.pagination import paginate


def _pack_or_404(pack_id):
    pack = BrandPack.objects.select_related('tenant', 'published_version').filter(pack_id=pack_id).first()
    if pack is None:
        raise Http404
    return pack


def _version_or_404(pack, number):
    version = pack.versions.prefetch_related('assets').filter(version=number).first()
    if version is None:
        raise Http404
    return version


def _not_found(message='Brand pack not found.'):
    return error('not_found', message, 404)


@vendor_auth(methods={'GET', 'POST'})
def brands(request):
    if request.method == 'POST':
        denied = _permission(request, 'brands_manage')
        return denied or _create_pack(request)
    qs = BrandPack.objects.select_related('tenant', 'published_version').order_by('name')
    tenant_id, err = _query_id(request, 'tenant')
    if err:
        return err
    if tenant_id is not None:
        qs = qs.filter(tenant_id=tenant_id)
    return paginate(request, qs, pack_summary)


@idempotent
def _create_pack(request):
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'tenant_id', 'pack_id', 'name'})
    if err:
        return err
    tenant = None
    if body.get('tenant_id') is not None:
        tenant_id, err = _integer(body['tenant_id'], 'tenant_id')
        if err:
            return err
        tenant = Tenant.objects.filter(pk=tenant_id).first()
        if tenant is None:
            return _field_error('tenant_id', 'Restaurant not found.')
        if BrandPack.objects.filter(tenant=tenant).exists():
            return error('pack_conflict', 'This restaurant already has a brand pack.', 409)
    name = str(body.get('name') or (tenant.org_name if tenant else '')).strip()[:40]
    if not name:
        return _field_error('name', 'Give the brand a name.')
    pack_id = str(body.get('pack_id') or (tenant.slug if tenant and tenant.slug else '')
                  or slugify_pack_id(name)).strip()
    if not packer.ID_RE.match(pack_id):
        return _field_error('pack_id', 'Use 2–40 lowercase letters, digits or dashes.')
    try:
        with transaction.atomic():
            pack = BrandPack.objects.create(pack_id=pack_id, name=name, tenant=tenant,
                                            created_by=request.user)
    except IntegrityError:
        return error('pack_conflict', 'A brand pack with this id already exists.', 409)
    return data_response(pack_summary(pack), status=201)


@vendor_auth(methods={'GET'})
def brand_detail(request, pack_id):
    try:
        pack = _pack_or_404(pack_id)
    except Http404:
        return _not_found()
    data = pack_summary(pack)
    data['versions'] = [
        version_data(v, include_brand=False)
        for v in pack.versions.prefetch_related('assets').order_by('-version')
    ]
    return data_response(data)


@vendor_auth(methods={'GET'})
def brand_version_detail(request, pack_id, version):
    try:
        pack = _pack_or_404(pack_id)
        row = _version_or_404(pack, version)
    except Http404:
        return _not_found('Brand pack version not found.')
    return data_response(version_data(row))


@vendor_auth(permission='brands.manage', methods={'POST'})
@idempotent
def brand_versions(request, pack_id):
    try:
        pack = _pack_or_404(pack_id)
    except Http404:
        return _not_found()
    if not request.META.get('CONTENT_TYPE', '').startswith('multipart/form-data'):
        # A JSON body (no files) is accepted too.
        body, err = parse_json(request, max_bytes=256 * 1024)
        if err:
            return err
        fields = body
        files = {}
    else:
        fields = request.POST
        files = request.FILES
    raw_brand = fields.get('brand')
    if isinstance(raw_brand, str):
        try:
            raw_brand = json.loads(raw_brand)
        except json.JSONDecodeError:
            return _field_error('brand', 'brand must be the brand.json as JSON.')
    if not isinstance(raw_brand, dict):
        return _field_error('brand', 'brand must be the brand.json as a JSON object.')
    uploads = {}
    for field, name in UPLOAD_FIELDS.items():
        upload = files.get(field) if hasattr(files, 'get') else None
        if upload is None:
            continue
        if upload.size > settings.BRAND_PACK_MAX_BYTES:
            return _field_error(field, 'Files must be at most 8 MiB.')
        uploads[name] = upload.read()
    remove = {
        part.strip() for part in str(fields.get('remove') or '').split(',') if part.strip()
    }
    unknown = remove - set(packer.IMAGE_FILES)
    if unknown or 'mark.png' in remove:
        return _field_error('remove', 'Only optional files can be removed (not mark.png).')
    base = None
    if fields.get('from_version'):
        number, err = _integer(fields.get('from_version'), 'from_version')
        if err:
            return err
        base = pack.versions.filter(version=number).first()
        if base is None:
            return _field_error('from_version', 'That version does not exist.')
    try:
        row = save_version(pack, raw_brand, uploads=uploads, remove=remove, from_version=base,
                           notes=str(fields.get('notes') or ''), user=request.user)
    except BrandInvalid as exc:
        return error('brand_invalid', 'The brand pack is not valid yet.', 422,
                     {'validation': exc.report.errors, 'warnings': exc.report.warnings})
    except packer.PackError as exc:
        return error('brand_invalid', str(exc), 422, {'validation': [str(exc)]})
    audit(ControlEvent.Action.BRAND_VERSION_CREATE, actor=request.user, tenant=pack.tenant,
          pack_id=pack.pack_id, version=row.version)
    row = BrandPackVersion.objects.prefetch_related('assets').select_related('pack').get(pk=row.pk)
    return data_response(version_data(row), status=201)


@vendor_auth(permission='brands.manage', methods={'POST'})
@idempotent
def brand_publish(request, pack_id):
    try:
        pack = _pack_or_404(pack_id)
    except Http404:
        return _not_found()
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'version'})
    if err:
        return err
    number, err = _integer(body.get('version'), 'version')
    if err:
        return err
    row = pack.versions.filter(version=number).first()
    if row is None:
        return _field_error('version', 'That version does not exist.')
    publish(pack, row)
    audit(ControlEvent.Action.BRAND_PUBLISH, actor=request.user, tenant=pack.tenant,
          pack_id=pack.pack_id, version=row.version)
    return data_response(pack_summary(pack))


ASSET_TYPES = {'.png': 'image/png', '.ico': 'image/x-icon'}


@vendor_auth(methods={'GET'})
def brand_asset(request, pack_id, version, name):
    asset = BrandAsset.objects.filter(
        version__pack__pack_id=pack_id, version__version=version, name=name,
    ).first()
    if asset is None:
        return _not_found('Brand asset not found.')
    content_type = ASSET_TYPES.get(name[name.rfind('.'):], 'application/octet-stream')
    return bytes_download(asset.content, name, content_type=content_type, inline=True)


@vendor_auth(methods={'GET'})
def brand_archive(request, pack_id, version):
    row = BrandPackVersion.objects.filter(pack__pack_id=pack_id, version=version).first()
    if row is None or not row.archive:
        return _not_found('Brand pack version not found.')
    return bytes_download(row.archive, f'{pack_id}-v{version}.alphabrand',
                          content_type='application/zip')


@vendor_auth(methods={'POST'})
def analyze_logo(request):
    upload = request.FILES.get('file')
    if upload is None:
        return _field_error('file', 'Choose a logo image.')
    if upload.size > settings.BRAND_PACK_MAX_BYTES:
        return _field_error('file', 'The logo must be at most 8 MiB.')
    try:
        result = packer.suggest_colors(upload.read())
    except packer.PackError as exc:
        return _field_error('file', str(exc))
    return data_response(result)


@vendor_auth(methods={'GET'})
def presets(request):
    return data_response({
        'regions': {
            code: {'label': preset['label'], 'phone_prefix': preset['phone_prefix'],
                   **preset['region'], 'payments': preset['payments'],
                   'receipt': preset['receipt']}
            for code, preset in packer.REGION_PRESETS.items()
        },
        'tenders': list(packer.TENDERS),
        'languages': list(packer.LANGUAGES),
        'keyboards': list(packer.KEYBOARDS),
        'default_paper': packer.DEFAULT_PAPER,
    })


@vendor_auth(permission='brands.manage', methods={'POST'})
@idempotent
def brand_installer(request, pack_id, version):
    from releases.services import InstallerError, build_branded_installer, download_data
    try:
        pack = _pack_or_404(pack_id)
        row = _version_or_404(pack, version)
    except Http404:
        return _not_found('Brand pack version not found.')
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'release_id', 'engine_release_id', 'install_code_id',
                                        'role', 'server_url'})
    if err:
        return err
    ids = {}
    for field in ('release_id', 'engine_release_id', 'install_code_id'):
        if body.get(field) in (None, ''):
            ids[field] = None
            continue
        ids[field], err = _integer(body[field], field)
        if err:
            return err
    if ids['release_id'] is None:
        return _field_error('release_id', 'Choose the till release to brand.')
    role = body.get('role') or None
    if role not in (None, 'main', 'terminal'):
        return _field_error('role', 'Use main or terminal.')
    server_url = str(body.get('server_url') or '').strip()
    if server_url and not server_url.startswith(('http://', 'https://')):
        return _field_error('server_url', 'Use an http:// or https:// address.')
    try:
        download = build_branded_installer(
            row, release_id=ids['release_id'], engine_release_id=ids['engine_release_id'],
            install_code_id=ids['install_code_id'], role=role, server_url=server_url,
            user=request.user,
        )
    except InstallerError as exc:
        return error(exc.code, exc.message, exc.status)
    audit(ControlEvent.Action.INSTALLER_BUILD, actor=request.user, tenant=pack.tenant,
          pack_id=pack.pack_id, version=row.version, download_id=download.pk,
          sha256=download.sha256)
    return data_response(download_data(download), status=201)


@vendor_auth(methods={'POST'})
def brand_snapshots(request, pack_id, version):
    try:
        pack = _pack_or_404(pack_id)
        row = _version_or_404(pack, version)
    except Http404:
        return _not_found('Brand pack version not found.')
    available, detail = render_snapshots(row)
    if not available:
        return data_response({'available': False, 'reason': detail})
    base = f'/api/admin/brands/{pack.pack_id}/versions/{row.version}/snapshots'
    return data_response({
        'available': True,
        'images': [{'name': name, 'url': f'{base}/{name}'} for name in detail],
    })


@vendor_auth(methods={'GET'})
def brand_snapshot_file(request, pack_id, version, name):
    row = BrandPackVersion.objects.select_related('pack').filter(
        pack__pack_id=pack_id, version=version,
    ).first()
    if row is None or '/' in name or not name.endswith('.png'):
        return _not_found('Snapshot not found.')
    path = snapshots_dir(row) / name
    if not path.is_file():
        return _not_found('Snapshot not found.')
    return file_download(path, name, content_type='image/png')
