"""Public release endpoints: channel update manifests the till reads
(``{version, url, sha256, notes}``), the installers behind them, and shared
download links (signed, expiring)."""
from django.core import signing
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from releases.models import Channel, Release
from releases.services import unsign_download
from vendor_api.common import file_download, public_url, resolve_path

def _missing(message, status=404):
    response = JsonResponse({'success': False, 'message': message}, status=status)
    response['Cache-Control'] = 'no-store'
    return response


@require_GET
def update_manifest(request, product, channel):
    row = Channel.objects.select_related('release').filter(product=product, name=channel).first()
    if row is None or row.release is None or not row.release.path:
        return _missing('No version is published on this channel.')
    release = row.release
    path = f'/api/v1/updates/{product}/{channel}/{release.pk}/{release.filename}'
    response = JsonResponse({
        'version': release.version,
        'url': public_url(request, path),
        'sha256': release.sha256,
        'notes': release.notes,
    })
    response['Cache-Control'] = 'no-cache'
    return response


@require_GET
def update_file(request, product, channel, release_id, filename):
    row = Channel.objects.filter(product=product, name=channel).first()
    release = Release.objects.filter(pk=release_id, product=product).first()
    # Only the version the channel points to is public.
    if row is None or release is None or row.release_id != release.pk or release.filename != filename:
        return _missing('Not found.')
    path = resolve_path(release.path)
    if not path.is_file():
        return _missing('The installer is missing on the server.', 410)
    return file_download(path, release.filename, sha256=release.sha256)


@require_GET
def shared_download(request, signed):
    try:
        download = unsign_download(signed)
    except signing.SignatureExpired:
        return _missing('This download link has expired. Ask for a new one.', 410)
    except signing.BadSignature:
        return _missing('This download link is not valid.')
    path = resolve_path(download.path)
    if not path.is_file():
        return _missing('The file is missing on the server.', 410)
    return file_download(path, download.filename, sha256=download.sha256)
