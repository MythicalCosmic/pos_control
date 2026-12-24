"""Releases, channels, downloads and branded installers."""
import json
import re
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core import signing
from django.utils import timezone

from brands import packer
from brands.services import version_files, version_ref
from releases.models import Channel, Download, Release, ReleaseSource
from vendor_api.common import resolve_path, safe_filename
from vendor_api.serializers import actor_data, iso, tenant_ref


VERSION_RE = re.compile(r'^[0-9][0-9A-Za-z.+-]{0,39}$')
SHARE_SALT = 'releases.download-share'


class InstallerError(Exception):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def release_ref(release):
    if release is None:
        return None
    return {'id': release.pk, 'product': release.product, 'version': release.version}


def release_data(release):
    return {
        'id': release.pk,
        'product': release.product,
        'version': release.version,
        'notes': release.notes,
        'source': release.source,
        'artifact': ({'filename': release.filename, 'size': release.size, 'sha256': release.sha256}
                     if release.path else None),
        'channels': [c.name for c in release.channels.all()],
        'created_by': actor_data(release.created_by),
        'created_at': iso(release.created_at),
    }


def manifest_path(channel):
    return f'/api/v1/updates/{channel.product}/{channel.name}/manifest.json'


def channel_data(channel, *, request=None, tenants=None):
    from vendor_api.common import public_url
    return {
        'id': channel.pk,
        'product': channel.product,
        'name': channel.name,
        'description': channel.description,
        'release': ({'id': channel.release_id, 'version': channel.release.version}
                    if channel.release_id else None),
        'manifest_url': public_url(request, manifest_path(channel)),
        'tenants': tenants if tenants is not None else [],
        'updated_by': actor_data(channel.updated_by),
        'updated_at': iso(channel.updated_at),
    }


def download_data(download):
    return {
        'id': download.pk,
        'tenant': tenant_ref(download.tenant) if download.tenant_id else None,
        'kind': download.kind,
        'label': download.label,
        'filename': download.filename,
        'size': download.size,
        'sha256': download.sha256,
        'release': release_ref(download.release),
        'engine_release': release_ref(download.engine_release),
        'brand_version': version_ref(download.brand_version),
        'install_code_id': download.install_code_id,
        'created_by': actor_data(download.created_by),
        'created_at': iso(download.created_at),
    }


def sign_download(download, hours):
    """A signed link value; the expiry is inside the signature."""
    expires = timezone.now() + timedelta(hours=hours)
    value = signing.dumps({'d': download.pk, 's': download.sha256[:16],
                           'e': int(expires.timestamp())}, salt=SHARE_SALT, compress=True)
    return value, expires


def unsign_download(value):
    data = signing.loads(value, salt=SHARE_SALT, max_age=14 * 86400)
    if int(data.get('e') or 0) < int(timezone.now().timestamp()):
        raise signing.SignatureExpired('The link has expired.')
    download = Download.objects.filter(pk=data.get('d')).first()
    if download is None or download.sha256[:16] != data.get('s'):
        raise signing.BadSignature('Unknown download.')
    return download


# --- Branded installer -------------------------------------------------------

def _release_file(release_id, product):
    release = Release.objects.filter(pk=release_id, product=product).first()
    if release is None:
        raise InstallerError('not_found', f'No {product} release with id {release_id}.', 404)
    if not release.path:
        raise InstallerError(
            'release_missing_file',
            f'{product.title()} {release.version} has no setup file on the control server: '
            'upload it on the Releases page first.',
        )
    path = resolve_path(release.path)
    if not path.is_file():
        raise InstallerError('release_missing_file',
                             f'The setup file of {release.version} is missing on disk.')
    return release, path


def build_branded_installer(version, *, release_id, engine_release_id=None, install_code_id=None,
                            role=None, server_url='', user=None):
    """Universal till setup + overlay (brand, engine, install.json) → Download."""
    from installs.models import InstallCode
    from vendor_api.secretbox import unseal

    release, setup_path = _release_file(release_id, Release.Product.TILL)
    engine_release, engine_path = (None, None)
    if engine_release_id:
        engine_release, engine_path = _release_file(engine_release_id, Release.Product.ENGINE)
    pack = version.pack
    install = {}
    code = None
    if install_code_id:
        code = InstallCode.objects.filter(pk=install_code_id, tenant_id=pack.tenant_id).first()
        if code is None:
            raise InstallerError('not_found', "That install code is not this restaurant's.", 404)
        if code.state() != InstallCode.State.ACTIVE:
            raise InstallerError('install_code_inactive', 'That install code can no longer be used.')
        install['install_code'] = unseal(code.code_sealed, purpose=code.code_purpose)
        install['role'] = code.role
    if role:
        install['role'] = role
    if server_url:
        install['server_url'] = server_url
    if engine_path is not None and install.get('role') == 'terminal':
        raise InstallerError('validation_error', 'A terminal does not need the till server installer.', 422)

    files = version_files(version)
    files['brand.json'] = packer.brand_json_bytes(version.brand)
    product = (version.brand.get('installer') or {}).get('product_name') or f'{pack.name} POS'
    stem = safe_filename(re.sub(r'\s+', '', product)) or 'AlphaPOS'
    suffix = f"-{install['role']}" if install.get('role') else ''
    filename = f'{stem}-Setup-{release.version}{suffix}.exe'
    folder = Path('downloads') / (pack.tenant.slug if pack.tenant_id and pack.tenant.slug
                                  else pack.pack_id)
    stamp = timezone.now().strftime('%Y%m%d-%H%M%S')
    relative = folder / stamp / filename
    target = resolve_path(relative)
    size, digest = packer.build_installer(
        setup_path, target, brand_files=files, engine_setup=engine_path,
        install_json=install or None,
    )
    role_label = {'main': ' (main till)', 'terminal': ' (terminal)'}.get(install.get('role'), '')
    return Download.objects.create(
        tenant=pack.tenant, kind=Download.Kind.BRANDED_INSTALLER,
        label=f'{product} {release.version}{role_label}'[:200],
        filename=filename, path=str(relative), size=size, sha256=digest,
        release=release, engine_release=engine_release, brand_version=version,
        install_code=code, created_by=user,
    )


# --- Outside sources -------------------------------------------------------

def import_downloads_manifest(data):
    """Keep the useful part of the downloads portal manifest (no local paths)."""
    groups = []
    for group in data.get('groups') or []:
        if not isinstance(group, dict):
            continue
        row = {'id': str(group.get('id') or '')[:40], 'name': str(group.get('name') or '')[:120],
               'place': str(group.get('place') or '')[:120], 'till': None, 'server': None,
               'older': {}}
        for item in group.get('items') or []:
            if not isinstance(item, dict):
                continue
            kind = item.get('kind')
            if kind in ('till', 'server') and row[kind] is None:
                row[kind] = str(item.get('version') or '')[:40] or None
                row['older'][kind] = [str(o.get('version'))[:40] for o in item.get('older') or []
                                      if isinstance(o, dict) and o.get('version')]
        groups.append(row)
    snapshot = {'imported_at': timezone.now().isoformat(), 'groups': groups}
    ReleaseSource.objects.update_or_create(
        kind=ReleaseSource.Kind.DOWNLOADS_MANIFEST, defaults={'data': snapshot},
    )
    return snapshot


TARGET_RE = re.compile(r'(?P<name>[A-Za-z_-]+)-(?P<version>\d+(?:\.\d+)+)(?:\.tar\.gz|\.patch|\.zip)?$')


def scan_update_repo():
    """Versions listed in the tufup repository's targets metadata."""
    root = getattr(settings, 'UPDATE_REPO_DIR', '')
    if not root:
        raise InstallerError('not_configured',
                             'UPDATE_REPO_DIR is not set on the control server.', 409)
    path = Path(root) / 'metadata' / 'targets.json'
    if not path.is_file():
        raise InstallerError('not_found', f'{path} was not found.', 404)
    try:
        data = json.loads(path.read_text('utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise InstallerError('invalid_metadata', f'targets.json could not be read: {exc}', 409)
    targets = ((data.get('signed') or {}).get('targets') or {}) if isinstance(data, dict) else {}
    versions = set()
    for name in targets:
        match = TARGET_RE.search(name.rsplit('/', 1)[-1])
        if match:
            versions.add(match.group('version'))

    def key(v):
        return [int(p) if p.isdigit() else 0 for p in v.split('.')]

    ordered = sorted(versions, key=key, reverse=True)
    snapshot = {'scanned_at': timezone.now().isoformat(), 'versions': ordered}
    ReleaseSource.objects.update_or_create(
        kind=ReleaseSource.Kind.UPDATE_REPO, defaults={'data': snapshot},
    )
    return snapshot


def sources():
    data = {row.kind: row.data for row in ReleaseSource.objects.all()}
    return {
        'update_repo': data.get(ReleaseSource.Kind.UPDATE_REPO),
        'downloads_manifest': data.get(ReleaseSource.Kind.DOWNLOADS_MANIFEST),
    }


def channel_for(product, name):
    return Channel.objects.select_related('release').filter(product=product, name=name).first()
