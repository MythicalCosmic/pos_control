"""Secrets kept at rest: AES-256-GCM, one random nonce per value, the value's
purpose bound in as associated data (a ciphertext copied onto another record
or field does not decrypt).

Stored form: ``v1:<key id>:<nonce b64>:<ciphertext b64>``. The key id lets old
values stay readable after a key change: ``CONTROL_SECRETS_KEY`` is the key
new values use; ``CONTROL_SECRETS_OLD_KEYS`` and the SECRET_KEY-derived key are
tried for reading. Without a dedicated key the SECRET_KEY-derived one is used
(works, but rotating SECRET_KEY would then lose the secrets).
"""
import base64
import hashlib
import os
import secrets as _secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


VERSION = 'v1'


class SecretError(Exception):
    """A stored secret could not be decrypted (wrong key, tampered value)."""


def _b64e(raw):
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def _b64d(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def new_key():
    """A fresh key for CONTROL_SECRETS_KEY."""
    return _b64e(os.urandom(32))


def _parse_key(text):
    try:
        raw = _b64d(text.strip())
    except (ValueError, TypeError) as exc:
        raise ImproperlyConfigured('CONTROL_SECRETS_KEY is not valid base64.') from exc
    if len(raw) != 32:
        raise ImproperlyConfigured('CONTROL_SECRETS_KEY must decode to 32 bytes.')
    return raw


def _derived_key():
    return HKDF(
        algorithm=hashes.SHA256(), length=32,
        salt=b'pos-control-secrets', info=b'secretbox v1',
    ).derive(settings.SECRET_KEY.encode('utf-8'))


def _key_id(key):
    return hashlib.sha256(key).hexdigest()[:8]


def _keys():
    """(primary key, {key id: key}) — the primary seals, all may unseal."""
    configured = getattr(settings, 'CONTROL_SECRETS_KEY', '')
    derived = _derived_key()
    primary = _parse_key(configured) if configured else derived
    readable = {_key_id(primary): primary, _key_id(derived): derived}
    for old in getattr(settings, 'CONTROL_SECRETS_OLD_KEYS', []):
        key = _parse_key(old)
        readable[_key_id(key)] = key
    return primary, readable


def seal(plaintext, *, purpose):
    """Encrypt ``plaintext`` for the given purpose ('' stays '')."""
    if plaintext in (None, ''):
        return ''
    primary, _ = _keys()
    nonce = os.urandom(12)
    ciphertext = AESGCM(primary).encrypt(
        nonce, str(plaintext).encode('utf-8'), purpose.encode('utf-8'),
    )
    return ':'.join((VERSION, _key_id(primary), _b64e(nonce), _b64e(ciphertext)))


def unseal(token, *, purpose):
    """Decrypt a value made by :func:`seal` for the same purpose."""
    if not token:
        return ''
    try:
        version, key_id, nonce, ciphertext = token.split(':')
    except ValueError as exc:
        raise SecretError('Malformed secret.') from exc
    if version != VERSION:
        raise SecretError('Unknown secret format.')
    _, readable = _keys()
    key = readable.get(key_id)
    if key is None:
        raise SecretError('The key this secret was sealed with is not configured.')
    try:
        plain = AESGCM(key).decrypt(_b64d(nonce), _b64d(ciphertext), purpose.encode('utf-8'))
    except (InvalidTag, ValueError) as exc:
        raise SecretError('Secret does not decrypt (tampered or wrong purpose).') from exc
    return plain.decode('utf-8')


def token(nbytes=32):
    """A random URL-safe token (for branch tokens, agent tokens…)."""
    return _secrets.token_urlsafe(nbytes)


def digest(value):
    """SHA-256 hex of a token: what the database keeps to look it up."""
    return hashlib.sha256(value.encode('utf-8')).hexdigest()
