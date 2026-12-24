"""Bits every v2 module needs: the audit trail, public links, file storage."""
import hashlib
import mimetypes
import os
import re
from pathlib import Path

from django.conf import settings
from django.http import FileResponse, HttpResponse

from licenses.models import ControlEvent


def audit(action, *, actor=None, tenant=None, license_key=None, **metadata):
    """Append one ControlEvent (the audit trail never changes afterwards)."""
    user = actor if getattr(actor, 'is_authenticated', False) else None
    return ControlEvent.objects.create(
        actor=user, action=action, tenant=tenant, license_key=license_key,
        metadata=metadata,
    )


def public_url(request, path):
    """Absolute URL of ``path`` (starting with /, or '' for the root) as the
    outside world reaches this service: CONTROL_PUBLIC_URL, else the host the
    request came in on."""
    base = getattr(settings, 'CONTROL_PUBLIC_URL', '')
    if not base:
        if request is None:
            return path
        base = request.build_absolute_uri('/').rstrip('/')
    return f'{base}{path}'



# --- Files under CONTROL_FILES_ROOT -------------------------------------------

SAFE_NAME = re.compile(r'[^A-Za-z0-9._-]+')


def safe_filename(name, default='file'):
    cleaned = SAFE_NAME.sub('-', os.path.basename(str(name or ''))).strip('.-')
    return cleaned[:180] or default


def files_root():
    root = Path(settings.CONTROL_FILES_ROOT)
    root.mkdir(parents=True, exist_ok=True)
    return root


def resolve_path(relative):
    """The absolute path of a stored file; refuses anything outside the root."""
    root = files_root().resolve()
    path = (root / relative).resolve()
    if root not in path.parents and path != root:
        raise ValueError('Path escapes CONTROL_FILES_ROOT.')
    return path


def store_upload(upload, folder, filename):
    """Stream an uploaded file to ``folder/filename``; returns
    (relative path, size, sha256)."""
    relative = Path(folder) / safe_filename(filename)
    target = resolve_path(relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    partial = target.with_suffix(target.suffix + '.part')
    with open(partial, 'wb') as handle:
        for chunk in upload.chunks():
            handle.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    os.replace(partial, target)
    return str(relative), size, digest.hexdigest()


def file_download(path, filename, *, content_type=None, sha256=''):
    """Stream a file to the browser/till with its name and checksum."""
    content_type = content_type or mimetypes.guess_type(filename)[0] or 'application/octet-stream'
    response = FileResponse(open(path, 'rb'), content_type=content_type, as_attachment=True,
                            filename=filename)
    if sha256:
        response['X-Content-SHA256'] = sha256
    response['Cache-Control'] = 'no-store'
    return response


def bytes_download(data, filename, *, content_type='application/octet-stream', inline=False):
    response = HttpResponse(bytes(data), content_type=content_type)
    disposition = 'inline' if inline else 'attachment'
    response['Content-Disposition'] = f'{disposition}; filename="{safe_filename(filename)}"'
    response['X-Content-SHA256'] = hashlib.sha256(bytes(data)).hexdigest()
    response['Cache-Control'] = 'no-store'
    return response
