"""Brand pack tools (BRAND_PACK.md v1), usable without Django.

As a library::

    from brands import packer
    report = packer.validate_pack('sultan.alphabrand')
    receipt = packer.make_receipt_logo(open('mark.png', 'rb').read())
    packer.build_installer('AlphaPOS-Setup-1.0.27.exe', 'out.exe',
                           brand_files=packer.read_pack('sultan.alphabrand'))

As a command::

    python -m brands.packer validate sultan.alphabrand
    python -m brands.packer receipt mark.png -o receipt.png
    python -m brands.packer ico mark.png -o app.ico
    python -m brands.packer colors logo.png
    python -m brands.packer export ./sultan-pack -o sultan.alphabrand
    python -m brands.packer installer --setup AlphaPOS-Setup-1.0.27.exe \\
        --pack sultan.alphabrand [--engine AlphaPOS-Server-Setup.exe] \\
        [--install-code K7QD-2MHX-9TPA --role main] -o SultanTandir-Setup.exe
    python -m brands.packer inspect SultanTandir-Setup.exe

Only Pillow and the standard library are needed.
"""
from __future__ import annotations

import argparse
import colorsys
import copy
import hashlib
import io
import json
import os
import re
import struct
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError


SCHEMA = 1
MAX_PACK_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
RECEIPT_WIDTH = 576
RECEIPT_MAX_HEIGHT = 400
RECEIPT_LOGO_HEIGHT = 200
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)
MARK_MIN = 512
MARK_STORE = 1024
OVERLAY_MAGIC = b'ALPHAPOS-OVERLAY'
FOOTER = struct.Struct('<16sQQ')  # magic, zip_offset, zip_length: 32 bytes
ENGINE_ENTRY = 'engine/AlphaPOS-Server-Setup.exe'

FILES = ('brand.json', 'mark.png', 'wordmark.png', 'wordmark-dark.png',
         'receipt.png', 'app.ico', 'splash.png')
IMAGE_FILES = FILES[1:]
ID_RE = re.compile(r'^[a-z0-9-]{2,40}$')
HEX_RE = re.compile(r'^#[0-9A-Fa-f]{6}$')
TENDERS = ('CASH', 'CARD', 'HUMO', 'UZCARD', 'PAYME', 'CLICK')
LANGUAGES = ('uz', 'ru', 'en', 'tr')
KEYBOARDS = ('uz', 'ru', 'uz-cyrl', 'en', 'tr')
LOOKS = ('light', 'dark', 'auto')

Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


class PackError(ValueError):
    """The pack (or a file in it) cannot be used."""


# --- Regions -------------------------------------------------------------

REGION_PRESETS = {
    'UZ': {
        'label': 'Uzbekistan',
        'region': {
            'country': 'UZ', 'time_zone': 'Asia/Tashkent', 'utc_offset_minutes': 300,
            'currency': {'code': 'UZS', 'symbol': "so'm", 'decimals': 0, 'symbol_after': True},
            'language': 'uz', 'keyboard': 'uz', 'map_center': [41.2995, 69.2401],
        },
        'payments': {'mode': 'server', 'methods': []},
        'receipt': {'thanks': 'XARIDINGIZ UCHUN RAHMAT!'},
        'phone_prefix': '+998',
    },
    'TR': {
        'label': 'Turkey',
        'region': {
            'country': 'TR', 'time_zone': 'Europe/Istanbul', 'utc_offset_minutes': 180,
            'currency': {'code': 'TRY', 'symbol': 'TL', 'decimals': 2, 'symbol_after': True},
            'language': 'tr', 'keyboard': 'tr', 'map_center': [41.0082, 28.9784],
        },
        'payments': {'mode': 'fixed', 'methods': [
            {'code': 'CASH', 'label': 'Nakit'}, {'code': 'CARD', 'label': 'Kart'},
        ]},
        'receipt': {'thanks': 'TEŞEKKÜR EDERİZ!'},
        'phone_prefix': '+90',
    },
}

DEFAULT_PAPER = '#FBF7F2'


def default_brand(pack_id='my-cafe', name='My Cafe', country='UZ'):
    """A complete brand.json for a fresh pack (region from a preset)."""
    preset = REGION_PRESETS.get(country, REGION_PRESETS['UZ'])
    return {
        'schema': SCHEMA,
        'id': pack_id,
        'version': 1,
        'name': name,
        'tagline': '',
        'powered_by': True,
        'colors': {
            'primary': '#1BA36D', 'on_primary': '#FFFFFF',
            'accent': '#D9A441', 'paper': DEFAULT_PAPER,
        },
        'look': 'light',
        'region': copy.deepcopy(preset['region']),
        'payments': copy.deepcopy(preset['payments']),
        'receipt': {'title': name.upper()[:40], 'thanks': preset['receipt']['thanks'], 'footer': ''},
        'features': {'smart_coin': False, 'ready_voice': False},
        'updates': {'manifest_url': ''},
        'installer': {'product_name': f'{name} POS'[:60], 'shortcut_name': f'{name} POS'[:60]},
    }


# --- Colours (WCAG, exactly as the till's crates/app/src/theme.rs) -------

def _rgb(hex_color):
    value = hex_color.lstrip('#')
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def to_hex(rgb):
    return '#' + ''.join(f'{max(0, min(255, round(c))):02X}' for c in rgb)


def luminance(hex_color):
    def lin(c):
        c = c / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = _rgb(hex_color)
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def contrast(a, b):
    x, y = luminance(a) + 0.05, luminance(b) + 0.05
    return max(x, y) / min(x, y)


def mix(a, b, t):
    """``a`` moved ``t`` of the way towards ``b``."""
    x, y = _rgb(a), _rgb(b)
    return to_hex(tuple(x[i] + (y[i] - x[i]) * t for i in range(3)))


def default_on_primary(primary):
    """White when it reads on the primary (4.5:1), else near-black."""
    if contrast('#FFFFFF', primary) >= 4.5:
        return '#FFFFFF'
    dark = '#111111'
    return dark if contrast(dark, primary) >= contrast('#FFFFFF', primary) else '#FFFFFF'


def default_accent(primary):
    """A warm companion highlight: the primary's hue turned 35°, mid light."""
    r, g, b = (c / 255.0 for c in _rgb(primary))
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    h = (h + 35 / 360) % 1.0
    s = max(0.45, min(0.85, s))
    l = 0.56
    return to_hex(tuple(c * 255 for c in colorsys.hls_to_rgb(h, l, s)))


def readable_primary(color, *, against='#FFFFFF', minimum=4.5):
    """Darken ``color`` until white text on it (and it on white) reaches 4.5:1."""
    current = color
    for _ in range(40):
        if contrast(current, against) >= minimum:
            return current
        current = mix(current, '#000000', 0.06)
    return current


def _saturation(hex_color):
    r, g, b = (c / 255.0 for c in _rgb(hex_color))
    _, l, s = colorsys.rgb_to_hls(r, g, b)
    return s, l


def _hue(hex_color):
    r, g, b = (c / 255.0 for c in _rgb(hex_color))
    return colorsys.rgb_to_hls(r, g, b)[0]


# --- Images ---------------------------------------------------------------

def open_image(data):
    """Decode image bytes (PNG/JPEG/WebP/ICO…) or raise PackError."""
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise PackError('The file is not an image the control center can read.') from exc
    return image


def _png(image, **params):
    buf = io.BytesIO()
    image.save(buf, format='PNG', optimize=True, **params)
    return buf.getvalue()


def prepare_mark(data, *, size=MARK_STORE):
    """Any logo image → a square, transparent RGBA PNG of ``size`` px.

    Transparent margins are trimmed, the logo is centred on a transparent
    square with a little air, and scaled (up or down) to ``size``."""
    image = ImageOps.exif_transpose(open_image(data)).convert('RGBA')
    bbox = image.getchannel('A').getbbox()
    if bbox:
        image = image.crop(bbox)
    side = max(image.size)
    side = int(side * 1.04) or 1
    square = Image.new('RGBA', (side, side), (0, 0, 0, 0))
    square.paste(image, ((side - image.width) // 2, (side - image.height) // 2), image)
    return _png(square.resize((size, size), Image.Resampling.LANCZOS))


def make_receipt_logo(data, *, width=RECEIPT_WIDTH, logo_height=RECEIPT_LOGO_HEIGHT,
                      max_height=RECEIPT_MAX_HEIGHT):
    """The receipt logo: 1-bit, exactly ``width`` dots wide, at most
    ``max_height`` high, the mark centred and Floyd–Steinberg dithered (what a
    58/80 mm thermal printer can print)."""
    image = ImageOps.exif_transpose(open_image(data)).convert('RGBA')
    bbox = image.getchannel('A').getbbox()
    if bbox:
        image = image.crop(bbox)
    # Flatten on white paper.
    paper = Image.new('RGBA', image.size, (255, 255, 255, 255))
    paper.alpha_composite(image)
    gray = paper.convert('L')
    target_h = min(logo_height, max_height - 8)
    scale = min(target_h / gray.height, (width - 16) / gray.width)
    new_size = (max(1, round(gray.width * scale)), max(1, round(gray.height * scale)))
    gray = gray.resize(new_size, Image.Resampling.LANCZOS)
    gray = ImageOps.autocontrast(gray, cutoff=1)
    canvas = Image.new('L', (width, min(max_height, gray.height + 8)), 255)
    canvas.paste(gray, ((width - gray.width) // 2, 4))
    one_bit = canvas.convert('1', dither=Image.Dither.FLOYDSTEINBERG)
    return _png(one_bit)


def make_ico(data, *, sizes=ICO_SIZES):
    """A Windows icon with every size from 16 to 256 px."""
    image = open_image(data).convert('RGBA')
    side = max(image.size)
    square = Image.new('RGBA', (side, side), (0, 0, 0, 0))
    square.paste(image, ((side - image.width) // 2, (side - image.height) // 2), image)
    if side < max(sizes):
        square = square.resize((max(sizes), max(sizes)), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    square.save(buf, format='ICO', sizes=[(s, s) for s in sizes])
    return buf.getvalue()


def suggest_colors(data, *, count=6):
    """Colours taken from a logo: the dominant opaque colours and up to three
    ready palettes (primary, on_primary, accent, paper)."""
    image = ImageOps.exif_transpose(open_image(data)).convert('RGBA')
    image.thumbnail((256, 256))
    alpha = image.getchannel('A')
    has_alpha = alpha.getextrema()[0] < 250
    pixels = [px[:3] for px in image.getdata() if px[3] >= 160]
    warnings = []
    if not pixels:
        raise PackError('The logo is fully transparent.')
    sample = Image.new('RGB', (len(pixels), 1))
    sample.putdata(pixels)
    quantized = sample.quantize(colors=12, method=Image.Quantize.MEDIANCUT)
    palette = quantized.getpalette() or []
    counts = sorted(quantized.getcolors() or [], reverse=True)
    total = sum(n for n, _ in counts) or 1
    dominant = []
    for n, index in counts:
        rgb = palette[index * 3:index * 3 + 3]
        if len(rgb) < 3:
            continue
        dominant.append({'hex': to_hex(rgb), 'share': round(n / total, 3)})
    dominant = dominant[:count]

    def usable(entry):
        s, l = _saturation(entry['hex'])
        return s >= 0.25 and 0.08 <= l <= 0.85

    colourful = [d for d in dominant if usable(d)]
    if not colourful:
        warnings.append('The logo has almost no colour: a neutral palette is suggested.')
        colourful = [{'hex': '#2F3A33', 'share': 0}]
    base = colourful[0]['hex']
    primary = readable_primary(base)
    accent = None
    for entry in colourful[1:]:
        distance = abs(_hue(entry['hex']) - _hue(base))
        distance = min(distance, 1 - distance)
        if distance >= 30 / 360 or abs(_saturation(entry['hex'])[1] - _saturation(base)[1]) > 0.25:
            accent = entry['hex']
            break
    accent = accent or default_accent(primary)

    def palette_for(label, p, a, paper):
        on = default_on_primary(p)
        return {'primary': p, 'on_primary': on, 'accent': a, 'paper': paper,
                'contrast_on_primary': round(contrast(on, p), 2), 'label': label}

    suggestions = [
        palette_for('From the logo', primary, accent, DEFAULT_PAPER),
        palette_for('Deeper', readable_primary(mix(primary, '#000000', 0.18), minimum=7), accent,
                    mix(primary, '#FFFFFF', 0.95)),
        palette_for('Calm white', primary, default_accent(primary), '#FFFFFF'),
    ]
    width, height = open_image(data).size
    if width != height:
        warnings.append('The logo is not square: it will be centred on a transparent square.')
    if min(width, height) < MARK_MIN:
        warnings.append(f'The logo is smaller than {MARK_MIN} px: it may look soft on big screens.')
    if not has_alpha:
        warnings.append('The logo has no transparent background: it shows as a tile on the till.')
    return {
        'width': width, 'height': height, 'has_alpha': has_alpha, 'square': width == height,
        'dominant': dominant, 'suggestions': suggestions, 'warnings': warnings,
    }


# --- brand.json -------------------------------------------------------------

def _merge(defaults, value):
    if isinstance(defaults, dict) and isinstance(value, dict):
        merged = dict(defaults)
        for key, item in value.items():
            merged[key] = _merge(defaults.get(key), item) if key in defaults else item
        return merged
    return value


def normalize_brand(data, *, pack_id=None, version=None):
    """Missing optional keys take the contract defaults; unknown keys stay
    (forward compatible). ``on_primary``/``accent`` default from primary."""
    if not isinstance(data, dict):
        raise PackError('brand.json must be a JSON object.')
    country = str((data.get('region') or {}).get('country') or 'UZ').upper()
    base = default_brand(
        pack_id or str(data.get('id') or 'my-cafe'),
        str(data.get('name') or 'My Cafe'),
        country if country in REGION_PRESETS else 'UZ',
    )
    colors_in = data.get('colors') if isinstance(data.get('colors'), dict) else {}
    brand = _merge(base, data)
    primary = str(brand['colors'].get('primary') or base['colors']['primary'])
    if HEX_RE.match(primary):
        if not colors_in.get('on_primary'):
            brand['colors']['on_primary'] = default_on_primary(primary)
        if not colors_in.get('accent'):
            brand['colors']['accent'] = default_accent(primary)
    if pack_id is not None:
        brand['id'] = pack_id
    if version is not None:
        brand['version'] = version
    return brand


def validate_brand(brand):
    """(errors, warnings) for a brand.json object."""
    errors, warnings = [], []

    def need(cond, message):
        if not cond:
            errors.append(message)

    need(brand.get('schema') == SCHEMA, f'schema must be {SCHEMA}.')
    need(isinstance(brand.get('id'), str) and bool(ID_RE.match(brand.get('id') or '')),
         'id must be 2–40 lowercase letters, digits or dashes.')
    version = brand.get('version')
    need(isinstance(version, int) and not isinstance(version, bool) and version >= 1,
         'version must be a whole number from 1.')
    name = brand.get('name')
    need(isinstance(name, str) and 1 <= len(name.strip()) <= 40, 'name must be 1–40 characters.')
    need(isinstance(brand.get('powered_by', True), bool), 'powered_by must be true or false.')
    colors = brand.get('colors') or {}
    for key in ('primary', 'on_primary', 'accent', 'paper'):
        need(isinstance(colors.get(key), str) and bool(HEX_RE.match(colors.get(key) or '')),
             f'colors.{key} must look like #RRGGBB.')
    if not errors and contrast(colors['on_primary'], colors['primary']) < 4.5:
        warnings.append(
            f"Text on the primary colour reaches only {contrast(colors['on_primary'], colors['primary']):.1f}:1"
            ' (needs 4.5:1): the till will pick black or white itself.')
    if not errors and contrast(colors['primary'], colors['paper']) < 3:
        warnings.append('The primary colour is faint on the paper colour (under 3:1).')
    need(brand.get('look', 'light') in LOOKS, 'look must be light, dark or auto.')
    region = brand.get('region') or {}
    country = region.get('country')
    need(isinstance(country, str) and re.fullmatch(r'[A-Z]{2}', country or '') is not None,
         'region.country must be a two-letter code like UZ or TR.')
    need(isinstance(region.get('time_zone'), str) and 3 <= len(region.get('time_zone') or '') <= 64,
         'region.time_zone must be an IANA name like Asia/Tashkent.')
    offset = region.get('utc_offset_minutes')
    need(isinstance(offset, int) and not isinstance(offset, bool) and -720 <= offset <= 840,
         'region.utc_offset_minutes must be between -720 and 840.')
    currency = region.get('currency') or {}
    need(isinstance(currency.get('code'), str) and re.fullmatch(r'[A-Z]{3}', currency.get('code') or '') is not None,
         'region.currency.code must be three capital letters (ISO 4217).')
    need(isinstance(currency.get('symbol'), str) and 1 <= len(currency.get('symbol') or '') <= 8,
         'region.currency.symbol must be 1–8 characters.')
    need(currency.get('decimals') in (0, 2) and not isinstance(currency.get('decimals'), bool),
         'region.currency.decimals must be 0 or 2.')
    need(isinstance(currency.get('symbol_after'), bool), 'region.currency.symbol_after must be true or false.')
    need(region.get('language') in LANGUAGES, 'region.language must be uz, ru, en or tr.')
    need(region.get('keyboard') in KEYBOARDS, 'region.keyboard must be uz, ru, uz-cyrl, en or tr.')
    center = region.get('map_center')
    need(isinstance(center, list) and len(center) == 2
         and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in center)
         and -90 <= center[0] <= 90 and -180 <= center[1] <= 180,
         'region.map_center must be [latitude, longitude].')
    if country and country not in REGION_PRESETS:
        warnings.append('Only UZ and TR are full presets on the till: phones are taken as typed.')
    payments = brand.get('payments') or {}
    need(payments.get('mode') in ('server', 'fixed'), 'payments.mode must be server or fixed.')
    methods = payments.get('methods') or []
    need(isinstance(methods, list), 'payments.methods must be a list.')
    if isinstance(methods, list):
        for i, method in enumerate(methods):
            ok = (isinstance(method, dict) and method.get('code') in TENDERS
                  and isinstance(method.get('label'), str) and 1 <= len(method['label']) <= 24)
            need(ok, f'payments.methods[{i}] needs a code ({", ".join(TENDERS)}) and a 1–24 character label.')
        codes = [m.get('code') for m in methods if isinstance(m, dict)]
        need(len(codes) == len(set(codes)), 'payments.methods must not repeat a code.')
        if payments.get('mode') == 'fixed':
            need(bool(methods), 'payments.mode fixed needs at least one method.')
    receipt = brand.get('receipt') or {}
    for key, limit in (('title', 40), ('thanks', 64), ('footer', 200)):
        need(isinstance(receipt.get(key, ''), str) and len(receipt.get(key, '')) <= limit,
             f'receipt.{key} must be at most {limit} characters.')
    features = brand.get('features') or {}
    for key in ('smart_coin', 'ready_voice'):
        need(isinstance(features.get(key, False), bool), f'features.{key} must be true or false.')
    manifest = (brand.get('updates') or {}).get('manifest_url', '')
    need(isinstance(manifest, str) and (manifest == '' or manifest.startswith('https://')),
         'updates.manifest_url must start with https:// (or be empty).')
    installer = brand.get('installer') or {}
    for key in ('product_name', 'shortcut_name'):
        value = installer.get(key)
        need(isinstance(value, str) and 1 <= len(value) <= 60 and not re.search(r'[\\/:*?"<>|]', value),
             f'installer.{key} must be 1–60 characters without \\ / : * ? " < > |.')
    return errors, warnings


def validate_image(name, data):
    """(errors, warnings, info) for one image file of a pack."""
    errors, warnings, info = [], [], {}
    try:
        image = open_image(data)
    except PackError as exc:
        return [f'{name}: {exc}'], warnings, info
    info = {'width': image.width, 'height': image.height}
    fmt = (image.format or '').upper()
    if name.endswith('.png') and fmt != 'PNG':
        errors.append(f'{name} must be a PNG file (found {fmt or "unknown"}).')
    if name == 'app.ico' and fmt != 'ICO':
        errors.append('app.ico must be a Windows .ico file.')
    if name == 'mark.png':
        if image.width != image.height:
            errors.append('mark.png must be square.')
        if min(image.size) < MARK_MIN:
            errors.append(f'mark.png must be at least {MARK_MIN}x{MARK_MIN} (is {image.width}x{image.height}).')
        if 'A' not in image.getbands():
            warnings.append('mark.png has no transparency.')
    elif name == 'receipt.png':
        if image.mode != '1':
            errors.append('receipt.png must be 1-bit (black and white).')
        if image.width != RECEIPT_WIDTH:
            errors.append(f'receipt.png must be exactly {RECEIPT_WIDTH} px wide.')
        if image.height > RECEIPT_MAX_HEIGHT:
            errors.append(f'receipt.png must be at most {RECEIPT_MAX_HEIGHT} px high.')
    elif name == 'splash.png':
        if image.width < 1920 or image.height < 1080:
            errors.append('splash.png must be at least 1920x1080.')
        if abs(image.width / image.height - 16 / 9) > 0.02:
            errors.append('splash.png must be 16:9.')
    elif name in ('wordmark.png', 'wordmark-dark.png'):
        if image.height > image.width:
            warnings.append(f'{name} is taller than wide: a horizontal logo reads better.')
    elif name == 'app.ico':
        sizes = sorted(image.info.get('sizes') or [])
        if sizes and max(s[0] for s in sizes) < 256:
            warnings.append('app.ico has no 256 px image.')
    return errors, warnings, info


@dataclass
class Report:
    ok: bool = True
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    brand: dict | None = None
    files: dict = field(default_factory=dict)  # name -> {size, sha256, width?, height?}

    def as_dict(self):
        return {'ok': self.ok, 'errors': self.errors, 'warnings': self.warnings}


def validate_files(files):
    """Validate a pack given as ``{name: bytes}``."""
    report = Report()
    total = sum(len(v) for v in files.values())
    if total > MAX_PACK_BYTES:
        report.errors.append(f'The pack is {total / 1048576:.1f} MiB; at most 8 MiB are allowed.')
    for name in files:
        if name not in FILES:
            report.warnings.append(f'{name} is not part of a brand pack and is ignored by the till.')
    if 'brand.json' not in files:
        report.errors.append('brand.json is missing.')
    else:
        try:
            brand = json.loads(files['brand.json'].decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            report.errors.append('brand.json is not valid UTF-8 JSON.')
            brand = None
        if isinstance(brand, dict):
            report.brand = brand
            errors, warnings = validate_brand(brand)
            report.errors += errors
            report.warnings += warnings
        elif brand is not None:
            report.errors.append('brand.json must be a JSON object.')
    if 'mark.png' not in files:
        report.errors.append('mark.png is missing.')
    for name in IMAGE_FILES:
        if name not in files:
            continue
        errors, warnings, info = validate_image(name, files[name])
        report.errors += errors
        report.warnings += warnings
        report.files[name] = info
    for name, data in files.items():
        entry = report.files.setdefault(name, {})
        entry.update({'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
    if 'wordmark.png' not in files:
        report.warnings.append('wordmark.png missing: the till uses the mark and the name.')
    if 'splash.png' not in files:
        report.warnings.append('splash.png missing: the till shows the mark on the primary colour.')
    report.ok = not report.errors
    return report


def read_pack(path):
    """``{name: bytes}`` from a pack folder or a .alphabrand zip."""
    path = Path(path)
    if path.is_dir():
        return {p.name: p.read_bytes() for p in sorted(path.iterdir()) if p.is_file()}
    data = path.read_bytes()
    return read_pack_bytes(data)


def read_pack_bytes(data):
    if len(data) > MAX_PACK_BYTES:
        raise PackError('The pack is larger than 8 MiB.')
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            files = {}
            budget = MAX_PACK_BYTES
            for info in archive.infolist():
                if info.is_dir():
                    continue
                name = info.filename.split('/')[-1]
                if info.file_size > budget:
                    raise PackError('The pack expands to more than 8 MiB.')
                budget -= info.file_size
                files[name] = archive.read(info)
            return files
    except zipfile.BadZipFile as exc:
        raise PackError('The pack is not a valid .alphabrand (zip) file.') from exc


def validate_pack(path_or_files):
    files = path_or_files if isinstance(path_or_files, dict) else read_pack(path_or_files)
    return validate_files(files)


def complete_files(files):
    """Add the generated receipt.png and app.ico when the pack lacks them.
    Returns (files, generated names)."""
    files = dict(files)
    generated = []
    if 'mark.png' in files:
        if 'receipt.png' not in files:
            files['receipt.png'] = make_receipt_logo(files['mark.png'])
            generated.append('receipt.png')
        if 'app.ico' not in files:
            files['app.ico'] = make_ico(files['mark.png'])
            generated.append('app.ico')
    return files, generated


_ZIP_TIME = (2026, 1, 1, 0, 0, 0)


def export_alphabrand(files):
    """A deterministic .alphabrand zip (same files → same SHA-256)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            if name not in FILES:
                continue
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, files[name])
    data = buf.getvalue()
    if len(data) > MAX_PACK_BYTES:
        raise PackError('The exported pack is larger than 8 MiB.')
    return data


def brand_json_bytes(brand):
    return (json.dumps(brand, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


# --- Installer overlay (BRAND_PACK.md §3) ----------------------------------

def read_overlay(path):
    """The overlay zip bytes appended to an installer, or None."""
    with open(path, 'rb') as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        if size < FOOTER.size:
            return None
        handle.seek(size - FOOTER.size)
        magic, offset, length = FOOTER.unpack(handle.read(FOOTER.size))
        if magic != OVERLAY_MAGIC or offset + length + FOOTER.size != size:
            return None
        handle.seek(offset)
        return handle.read(length)


def _pe_size(path):
    """Size of the installer without an overlay already appended."""
    size = os.path.getsize(path)
    with open(path, 'rb') as handle:
        if size >= FOOTER.size:
            handle.seek(size - FOOTER.size)
            magic, offset, length = FOOTER.unpack(handle.read(FOOTER.size))
            if magic == OVERLAY_MAGIC and offset + length + FOOTER.size == size:
                return offset
        handle.seek(0)
        if handle.read(2) != b'MZ':
            raise PackError('The setup file is not a Windows program (no MZ header).')
    return size


def write_overlay_zip(target, *, brand_files=None, engine_setup=None, install_json=None):
    """Write the overlay zip into the open binary file ``target``."""
    with zipfile.ZipFile(target, 'w', compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
        for name in sorted(brand_files or {}):
            if name in FILES:
                info = zipfile.ZipInfo(f'brand/{name}', date_time=_ZIP_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, brand_files[name])
        if engine_setup:
            # Already compressed: store it.
            archive.write(engine_setup, ENGINE_ENTRY, compress_type=zipfile.ZIP_STORED)
        if install_json:
            info = zipfile.ZipInfo('install.json', date_time=_ZIP_TIME)
            archive.writestr(info, json.dumps(install_json, ensure_ascii=False, indent=2))


def build_installer(setup_path, out_path, *, brand_files=None, engine_setup=None,
                    install_json=None):
    """Universal setup + overlay → a branded installer at ``out_path``.

    ``brand_files`` = ``{name: bytes}`` of a pack (validated by the caller),
    ``engine_setup`` = path of the till server's installer (main tills),
    ``install_json`` = ``{"install_code", "server_url", "role"}`` presets.
    An overlay already on the setup is replaced. Returns (size, sha256)."""
    keep = _pe_size(setup_path)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = out_path.parent
    with tempfile.NamedTemporaryFile(dir=tmp_dir, delete=False, suffix='.zip') as zip_tmp:
        write_overlay_zip(zip_tmp, brand_files=brand_files, engine_setup=engine_setup,
                          install_json=install_json)
        zip_name = zip_tmp.name
    partial = out_path.with_suffix(out_path.suffix + '.part')
    try:
        digest = hashlib.sha256()
        with open(setup_path, 'rb') as src, open(partial, 'wb') as dst, open(zip_name, 'rb') as zsrc:
            remaining = keep
            while remaining:
                chunk = src.read(min(1 << 20, remaining))
                if not chunk:
                    raise PackError('The setup file changed while it was read.')
                dst.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            zip_length = 0
            while chunk := zsrc.read(1 << 20):
                dst.write(chunk)
                digest.update(chunk)
                zip_length += len(chunk)
            footer = FOOTER.pack(OVERLAY_MAGIC, keep, zip_length)
            dst.write(footer)
            digest.update(footer)
        os.replace(partial, out_path)
    finally:
        os.unlink(zip_name)
        if partial.exists():
            partial.unlink()
    return out_path.stat().st_size, digest.hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


# --- Command line -------------------------------------------------------------

def _cmd_validate(args):
    report = validate_pack(args.pack)
    for line in report.errors:
        print(f'error: {line}')
    for line in report.warnings:
        print(f'warning: {line}')
    print('OK' if report.ok else 'INVALID')
    return 0 if report.ok else 1


def _cmd_receipt(args):
    Path(args.output).write_bytes(make_receipt_logo(Path(args.image).read_bytes(),
                                                    logo_height=args.height))
    print(args.output)
    return 0


def _cmd_ico(args):
    Path(args.output).write_bytes(make_ico(Path(args.image).read_bytes()))
    print(args.output)
    return 0


def _cmd_colors(args):
    print(json.dumps(suggest_colors(Path(args.image).read_bytes()), indent=2))
    return 0


def _cmd_export(args):
    files = read_pack(args.pack)
    files, generated = complete_files(files)
    report = validate_files(files)
    if not report.ok:
        for line in report.errors:
            print(f'error: {line}', file=sys.stderr)
        return 1
    data = export_alphabrand(files)
    Path(args.output).write_bytes(data)
    print(f'{args.output} {len(data)} bytes sha256={hashlib.sha256(data).hexdigest()}'
          + (f' (generated {", ".join(generated)})' if generated else ''))
    return 0


def _cmd_installer(args):
    brand_files = None
    if args.pack:
        brand_files, _ = complete_files(read_pack(args.pack))
        report = validate_files(brand_files)
        if not report.ok:
            for line in report.errors:
                print(f'error: {line}', file=sys.stderr)
            return 1
    install = {}
    if args.install_code:
        install['install_code'] = args.install_code
    if args.server_url:
        install['server_url'] = args.server_url
    if args.role:
        install['role'] = args.role
    size, digest = build_installer(args.setup, args.output, brand_files=brand_files,
                                   engine_setup=args.engine, install_json=install or None)
    print(f'{args.output} {size} bytes sha256={digest}')
    return 0


def _cmd_inspect(args):
    overlay = read_overlay(args.installer)
    if overlay is None:
        print('no overlay (behaves as the universal setup)')
        return 0
    with zipfile.ZipFile(io.BytesIO(overlay)) as archive:
        for info in archive.infolist():
            print(f'{info.file_size:>12}  {info.filename}')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m brands.packer', description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('validate', help='check a pack folder or .alphabrand')
    p.add_argument('pack')
    p.set_defaults(func=_cmd_validate)
    p = sub.add_parser('receipt', help='make the 1-bit 576 px receipt logo')
    p.add_argument('image')
    p.add_argument('-o', '--output', default='receipt.png')
    p.add_argument('--height', type=int, default=RECEIPT_LOGO_HEIGHT)
    p.set_defaults(func=_cmd_receipt)
    p = sub.add_parser('ico', help='make app.ico (16–256 px)')
    p.add_argument('image')
    p.add_argument('-o', '--output', default='app.ico')
    p.set_defaults(func=_cmd_ico)
    p = sub.add_parser('colors', help='suggest colours from a logo')
    p.add_argument('image')
    p.set_defaults(func=_cmd_colors)
    p = sub.add_parser('export', help='folder → .alphabrand (adds receipt/icon)')
    p.add_argument('pack')
    p.add_argument('-o', '--output', required=True)
    p.set_defaults(func=_cmd_export)
    p = sub.add_parser('installer', help='universal setup + overlay → branded installer')
    p.add_argument('--setup', required=True)
    p.add_argument('--pack')
    p.add_argument('--engine')
    p.add_argument('--install-code')
    p.add_argument('--server-url')
    p.add_argument('--role', choices=('main', 'terminal'))
    p.add_argument('-o', '--output', required=True)
    p.set_defaults(func=_cmd_installer)
    p = sub.add_parser('inspect', help='list an installer\'s overlay')
    p.add_argument('installer')
    p.set_defaults(func=_cmd_inspect)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except PackError as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
