"""Brand pack versions: save (normalize, fix up images, generate the receipt
logo and icon, validate, export), publish, serialize, branded installers."""
import hashlib
import io
import json
import re
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from PIL import Image

from brands import packer
from brands.models import BrandAsset, BrandPack, BrandPackVersion
from vendor_api.serializers import actor_data, iso, tenant_ref


# Upload field → file name in the pack.
UPLOAD_FIELDS = {
    'mark': 'mark.png',
    'wordmark': 'wordmark.png',
    'wordmark_dark': 'wordmark-dark.png',
    'receipt': 'receipt.png',
    'app_ico': 'app.ico',
    'splash': 'splash.png',
}
GENERATED = ('receipt.png', 'app.ico')


class BrandInvalid(Exception):
    def __init__(self, report):
        super().__init__('The brand pack is not valid.')
        self.report = report


def slugify_pack_id(text):
    value = re.sub(r'[^a-z0-9]+', '-', str(text or '').lower()).strip('-')
    return value[:40].strip('-') or 'brand'


def _to_png(data, *, mode=None):
    image = packer.open_image(data)
    if mode:
        image = image.convert(mode)
    buf = io.BytesIO()
    image.save(buf, format='PNG', optimize=True)
    return buf.getvalue()


def fix_upload(name, data):
    """Make an uploaded file what the pack needs, so the owner never has to
    resize anything by hand. Returns the bytes to store."""
    if len(data) > packer.MAX_PACK_BYTES:
        raise packer.PackError(f'{name} is larger than 8 MiB.')
    if name == 'mark.png':
        image = packer.open_image(data)
        square = image.width == image.height and image.width >= packer.MARK_MIN
        if square and (image.format or '').upper() == 'PNG' and 'A' in image.getbands() \
                and image.width <= 2048:
            return data
        return packer.prepare_mark(data)
    if name == 'receipt.png':
        errors, _, _ = packer.validate_image(name, data)
        return data if not errors else packer.make_receipt_logo(data)
    if name == 'app.ico':
        image = packer.open_image(data)
        if (image.format or '').upper() == 'ICO':
            return data
        return packer.make_ico(data)
    if name == 'splash.png':
        errors, _, _ = packer.validate_image(name, data)
        if not errors:
            return data
        image = packer.open_image(data).convert('RGB')
        ratio = 16 / 9
        if image.width / image.height > ratio:
            new_w = round(image.height * ratio)
            left = (image.width - new_w) // 2
            image = image.crop((left, 0, left + new_w, image.height))
        else:
            new_h = round(image.width / ratio)
            top = (image.height - new_h) // 2
            image = image.crop((0, top, image.width, top + new_h))
        image = image.resize((1920, 1080), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        image.save(buf, format='PNG', optimize=True)
        return buf.getvalue()
    # Wordmarks: any image → PNG with transparency kept.
    image = packer.open_image(data)
    if (image.format or '').upper() == 'PNG':
        return data
    return _to_png(data, mode='RGBA')


def version_files(version):
    return {asset.name: bytes(asset.content) for asset in version.assets.all()}


@transaction.atomic
def save_version(pack, brand_data, *, uploads=None, remove=(), from_version=None,
                 notes='', user=None):
    """A new immutable version of ``pack``. ``uploads`` = {file name: bytes}.
    Raises BrandInvalid (with the report) or packer.PackError."""
    pack = BrandPack.objects.select_for_update().get(pk=pack.pk)
    next_number = (pack.versions.aggregate(top=Max('version'))['top'] or 0) + 1
    base = from_version or pack.versions.order_by('-version').first()
    files = {}
    if base is not None:
        for asset in base.assets.all():
            if asset.generated or asset.name in remove:
                continue
            files[asset.name] = bytes(asset.content)
    for name, data in (uploads or {}).items():
        files[name] = fix_upload(name, data)
    for name in remove:
        files.pop(name, None)

    brand = packer.normalize_brand(brand_data, pack_id=pack.pack_id, version=next_number)
    files['brand.json'] = packer.brand_json_bytes(brand)
    uploaded = set(files)
    files, _ = packer.complete_files(files)
    generated = [name for name in files if name not in uploaded]
    report = packer.validate_files(files)
    if not report.ok:
        raise BrandInvalid(report)
    archive = packer.export_alphabrand(files)

    version = BrandPackVersion.objects.create(
        pack=pack, version=next_number, brand=brand,
        validation=report.as_dict(), archive=archive,
        archive_sha256=hashlib.sha256(archive).hexdigest(),
        archive_size=len(archive), notes=str(notes or '')[:500], created_by=user,
    )
    for name, data in files.items():
        if name == 'brand.json':
            continue
        info = report.files.get(name, {})
        BrandAsset.objects.create(
            version=version, name=name, content=data,
            sha256=hashlib.sha256(data).hexdigest(), size=len(data),
            width=info.get('width'), height=info.get('height'),
            generated=name in generated,
        )
    if brand.get('name') and pack.name != brand['name']:
        pack.name = brand['name'][:40]
    pack.save()
    return version


def publish(pack, version):
    pack.published_version = version
    pack.save(update_fields=['published_version', 'updated_at'])
    return pack


def published_or_latest(pack):
    if pack.published_version_id:
        return pack.published_version
    return pack.versions.order_by('-version').first()


# --- Serializers ------------------------------------------------------------

def pack_summary(pack):
    latest = pack.versions.order_by('-version').values_list('version', flat=True).first()
    shown = published_or_latest(pack)
    return {
        'id': pack.pk,
        'pack_id': pack.pack_id,
        'name': pack.name,
        'tenant': tenant_ref(pack.tenant) if pack.tenant_id else None,
        'published_version': pack.published_version.version if pack.published_version_id else None,
        'latest_version': latest,
        'primary': (shown.brand.get('colors') or {}).get('primary') if shown else None,
        'created_at': iso(pack.created_at),
        'updated_at': iso(pack.updated_at),
    }


def asset_url(version, name):
    return f'/api/admin/brands/{version.pack.pack_id}/versions/{version.version}/assets/{name}'


def version_data(version, *, include_brand=True):
    assets = [
        {
            'name': asset.name, 'size': asset.size, 'sha256': asset.sha256,
            'width': asset.width, 'height': asset.height, 'generated': asset.generated,
            'url': asset_url(version, asset.name),
        }
        for asset in version.assets.all()
    ]
    data = {
        'id': version.pk,
        'pack_id': version.pack.pack_id,
        'version': version.version,
        'published': version.pack.published_version_id == version.pk,
        'assets': assets,
        'validation': version.validation or {'ok': True, 'errors': [], 'warnings': []},
        'archive': ({'size': version.archive_size, 'sha256': version.archive_sha256}
                    if version.archive_sha256 else None),
        'notes': version.notes,
        'created_by': actor_data(version.created_by),
        'created_at': iso(version.created_at),
    }
    if include_brand:
        data['brand'] = version.brand
    return data


def version_ref(version):
    if version is None:
        return None
    return {'pack_id': version.pack.pack_id, 'version': version.version}


# --- Real till snapshots (BRAND_PACK.md §4) ----------------------------------

def snapshots_dir(version):
    from vendor_api.common import resolve_path
    return resolve_path(Path('snapshots') / version.pack.pack_id / str(version.version))


def render_snapshots(version, *, timeout=180):
    """Run the Linux till with ``--snapshot`` when one is configured.
    Returns (available, reason or list of file names)."""
    binary = getattr(settings, 'TILL_SNAPSHOT_BINARY', '')
    if not binary:
        return False, ('No Linux till is installed on the control server '
                       '(TILL_SNAPSHOT_BINARY is not set): the live preview is the HTML mock.')
    if not Path(binary).is_file():
        return False, f'The till binary {binary} was not found on the control server.'
    out = snapshots_dir(version)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        pack_path = Path(tmp) / f'{version.pack.pack_id}.alphabrand'
        pack_path.write_bytes(bytes(version.archive))
        try:
            completed = subprocess.run(
                [binary, '--snapshot', str(out), '--brand-pack', str(pack_path)],
                capture_output=True, timeout=timeout, check=False,
                env={'PATH': '/usr/bin:/bin', 'HOME': tmp, 'SLINT_BACKEND': 'winit-software'},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f'The till could not render the snapshots: {exc}'
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout or b'').decode('utf-8', 'replace')[-400:]
        return False, f'The till exited with code {completed.returncode}: {tail}'
    names = sorted(p.name for p in out.glob('*.png'))
    return True, names


def brand_for_region(version):
    """Region block for install codes (country, time zone, language, currency)."""
    region = (version.brand or {}).get('region') or {}
    return {
        'country': region.get('country', ''),
        'time_zone': region.get('time_zone', ''),
        'language': region.get('language', ''),
        'currency': (region.get('currency') or {}).get('code', ''),
    }


def dumps(value):
    return json.dumps(value, ensure_ascii=False)
