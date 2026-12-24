"""Releases board, channels, downloads (docs/API_V2.md §4 downloads, §6)."""
import json
from collections import defaultdict
from pathlib import Path

from django.conf import settings
from django.db import IntegrityError, transaction

from licenses.models import ControlEvent, LicenseKey
from releases.models import Channel, Download, Release
from releases.services import (
    VERSION_RE,
    InstallerError,
    channel_data,
    download_data,
    import_downloads_manifest,
    release_data,
    scan_update_repo,
    sign_download,
    sources,
)
from tenants.models import Tenant
from tenants.portfolio import attach_latest_heartbeats
from vendor_api.auth import data_response, error, idempotent, parse_json, vendor_auth
from vendor_api.common import audit, file_download, public_url, resolve_path, safe_filename, store_upload
from vendor_api.helpers import _field_error, _integer, _permission, _query_id, _reject_unknown_fields
from vendor_api.pagination import paginate
from vendor_api.serializers import tenant_ref


def _installed(channels_by_name):
    """Which restaurant runs which version (latest heartbeat of every till)."""
    tenants = list(Tenant.objects.order_by('org_name'))
    keys = attach_latest_heartbeats(
        LicenseKey.objects.exclude(status=LicenseKey.Status.REVOKED).select_related('tenant')
    )
    per_tenant = defaultdict(lambda: {'till': set(), 'engine': set(), 'tills': 0})
    for key in keys:
        entry = per_tenant[key.tenant_id]
        entry['tills'] += 1
        event = getattr(key, '_latest_heartbeat', None) or None
        if event is None:
            continue
        payload = event.payload if isinstance(event.payload, dict) else {}
        engine = str(payload.get('engine_version') or event.client_version or '')[:40]
        if engine:
            entry['engine'].add(engine)
        if payload.get('till_version'):
            entry['till'].add(str(payload['till_version'])[:40])
    rows = []
    for tenant in tenants:
        entry = per_tenant.get(tenant.pk)
        rows.append({
            'tenant': tenant_ref(tenant),
            'channel': tenant.update_channel,
            'till_versions': sorted(entry['till']) if entry else [],
            'engine_versions': sorted(entry['engine']) if entry else [],
            'tills': entry['tills'] if entry else 0,
        })
    return rows


@vendor_auth(methods={'GET', 'POST'})
def releases(request):
    if request.method == 'POST':
        denied = _permission(request, 'releases_manage')
        return denied or _create_release(request)
    channels = list(Channel.objects.select_related('release', 'updated_by'))
    tenants_by_channel = defaultdict(list)
    for tenant in Tenant.objects.exclude(update_channel=''):
        tenants_by_channel[tenant.update_channel].append(tenant_ref(tenant))
    products = {}
    for product in Release.Product.values:
        products[product] = {
            'releases': [release_data(r) for r in Release.objects.filter(product=product)
                         .prefetch_related('channels').select_related('created_by')
                         .order_by('-created_at')],
            'channels': [channel_data(c, request=request,
                                      tenants=tenants_by_channel.get(c.name, []))
                         for c in channels if c.product == product],
        }
    return data_response({'products': products, 'installed': _installed(channels),
                          'sources': sources()})


@idempotent
def _create_release(request):
    multipart = request.META.get('CONTENT_TYPE', '').startswith('multipart/form-data')
    if multipart:
        fields = request.POST
        upload = request.FILES.get('file')
    else:
        fields, err = parse_json(request)
        if err:
            return err
        err = _reject_unknown_fields(fields, {'product', 'version', 'notes', 'server_path'})
        if err:
            return err
        upload = None
    product = str(fields.get('product') or '')
    version = str(fields.get('version') or '').strip()
    notes = str(fields.get('notes') or '')[:5000]
    if product not in Release.Product.values:
        return _field_error('product', 'Use till or engine.')
    if not VERSION_RE.match(version):
        return _field_error('version', 'Use a version like 1.0.27.')
    if Release.objects.filter(product=product, version=version).exists():
        return error('release_conflict', f'{product} {version} already exists.', 409)
    release = Release(product=product, version=version, notes=notes, created_by=request.user)
    if upload is not None:
        if upload.size > settings.RELEASE_UPLOAD_MAX_BYTES:
            return _field_error('file', 'The file is larger than the upload limit.')
        if not upload.name.lower().endswith('.exe'):
            return _field_error('file', 'Upload the Windows setup (.exe).')
        relative, size, sha = store_upload(upload, Path('releases') / product / version, upload.name)
        release.filename, release.path, release.size, release.sha256 = (
            safe_filename(upload.name), relative, size, sha)
        release.source = Release.Source.UPLOAD
    elif not multipart and fields.get('server_path'):
        root = getattr(settings, 'RELEASES_IMPORT_DIR', '')
        if not root:
            return error('not_configured', 'RELEASES_IMPORT_DIR is not set on the control server.', 409)
        source = Path(root, str(fields['server_path'])).resolve()
        if Path(root).resolve() not in source.parents or not source.is_file():
            return _field_error('server_path', f'No such file under {root}.')
        from brands.packer import sha256_file
        target_rel = Path('releases') / product / version / safe_filename(source.name)
        target = resolve_path(target_rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        import shutil
        shutil.copyfile(source, target)
        release.filename, release.path = safe_filename(source.name), str(target_rel)
        release.size, release.sha256 = target.stat().st_size, sha256_file(target)
        release.source = Release.Source.SERVER_FILE
    else:
        release.source = Release.Source.MANIFEST
    try:
        with transaction.atomic():
            release.save()
    except IntegrityError:
        return error('release_conflict', f'{product} {version} already exists.', 409)
    audit(ControlEvent.Action.RELEASE_CREATE, actor=request.user, release_id=release.pk,
          product=product, version=version, sha256=release.sha256)
    return data_response(release_data(release), status=201)


@vendor_auth(permission='releases.manage', methods={'POST'})
@idempotent
def channels(request):
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'product', 'name', 'description'})
    if err:
        return err
    product = str(body.get('product') or '')
    name = str(body.get('name') or '').strip().lower()
    from vendor_api.restaurants import SLUG_RE
    if product not in Release.Product.values:
        return _field_error('product', 'Use till or engine.')
    if not SLUG_RE.match(name):
        return _field_error('name', 'Use 2–40 lowercase letters, digits or dashes.')
    try:
        with transaction.atomic():
            channel = Channel.objects.create(product=product, name=name, updated_by=request.user,
                                             description=str(body.get('description') or '')[:255])
    except IntegrityError:
        return error('channel_conflict', 'This channel already exists.', 409)
    audit(ControlEvent.Action.CHANNEL_CREATE, actor=request.user, channel_id=channel.pk,
          product=product, name=name)
    return data_response(channel_data(channel, request=request), status=201)


@vendor_auth(permission='releases.manage', methods={'PATCH'})
@idempotent
def channel_detail(request, channel_id):
    channel = Channel.objects.select_related('release').filter(pk=channel_id).first()
    if channel is None:
        return error('not_found', 'Channel not found.', 404)
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'description'})
    if err:
        return err
    channel.description = str(body.get('description') or '')[:255]
    channel.updated_by = request.user
    channel.save()
    return data_response(channel_data(channel, request=request))


@vendor_auth(permission='releases.manage', methods={'POST'})
@idempotent
def channel_promote(request, channel_id):
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'release_id'})
    if err:
        return err
    release_id, err = _integer(body.get('release_id'), 'release_id')
    if err:
        return err
    with transaction.atomic():
        channel = Channel.objects.select_for_update().filter(pk=channel_id).first()
        if channel is None:
            return error('not_found', 'Channel not found.', 404)
        release = Release.objects.filter(pk=release_id, product=channel.product).first()
        if release is None:
            return _field_error('release_id', f'No {channel.product} release with that id.')
        if not release.path:
            return error('release_missing_file',
                         'This version has no installer on the control server, so tills '
                         'could not download it. Upload the setup first.', 409)
        previous = channel.release.version if channel.release_id else None
        channel.release = release
        channel.updated_by = request.user
        channel.save()
        audit(ControlEvent.Action.CHANNEL_PROMOTE, actor=request.user, channel_id=channel.pk,
              product=channel.product, channel=channel.name, version=release.version,
              previous=previous)
    channel = Channel.objects.select_related('release', 'updated_by').get(pk=channel.pk)
    return data_response(channel_data(channel, request=request))


@vendor_auth(permission='releases.manage', methods={'POST'})
@idempotent
def import_manifest(request):
    body, err = parse_json(request, max_bytes=512 * 1024)
    if err:
        return err
    if not isinstance(body.get('groups'), list):
        return _field_error('groups', 'This is not the downloads portal manifest.json.')
    snapshot = import_downloads_manifest(body)
    audit(ControlEvent.Action.MANIFEST_IMPORT, actor=request.user,
          groups=len(snapshot['groups']))
    return data_response(snapshot)


@vendor_auth(permission='releases.manage', methods={'POST'})
@idempotent
def scan_repo(request):
    try:
        snapshot = scan_update_repo()
    except InstallerError as exc:
        return error(exc.code, exc.message, exc.status)
    return data_response(snapshot)


def _downloads_qs():
    return Download.objects.select_related('tenant', 'release', 'engine_release',
                                           'brand_version__pack', 'created_by')


@vendor_auth(methods={'GET'})
def downloads(request):
    qs = _downloads_qs()
    tenant_id, err = _query_id(request, 'tenant')
    if err:
        return err
    if tenant_id is not None:
        qs = qs.filter(tenant_id=tenant_id)
    return paginate(request, qs.order_by('-created_at'), download_data)


@vendor_auth(methods={'GET'})
def download_file(request, download_id):
    download = Download.objects.filter(pk=download_id).first()
    if download is None:
        return error('not_found', 'Download not found.', 404)
    path = resolve_path(download.path)
    if not path.is_file():
        return error('file_missing', 'The file is missing on the control server.', 410)
    return file_download(path, download.filename, sha256=download.sha256)


@vendor_auth(methods={'POST'})
@idempotent
def download_share(request, download_id):
    download = _downloads_qs().filter(pk=download_id).first()
    if download is None:
        return error('not_found', 'Download not found.', 404)
    body, err = parse_json(request)
    if err:
        return err
    err = _reject_unknown_fields(body, {'hours'})
    if err:
        return err
    hours, err = _integer(body.get('hours', 72), 'hours', minimum=1, maximum=24 * 14)
    if err:
        return err
    value, expires = sign_download(download, hours)
    audit(ControlEvent.Action.DOWNLOAD_SHARE, actor=request.user, tenant=download.tenant,
          download_id=download.pk, hours=hours)
    return data_response({
        'url': public_url(request, f'/api/v1/downloads/{value}'),
        'expires_at': expires.isoformat().replace('+00:00', 'Z'),
    })


def dumps(value):
    return json.dumps(value)
