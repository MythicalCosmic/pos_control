"""Secrets at rest (vendor_api.secretbox)."""
import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.test import override_settings

from vendor_api import secretbox


def test_round_trip_and_random_nonce():
    a = secretbox.seal('branch-token', purpose='x:1')
    b = secretbox.seal('branch-token', purpose='x:1')
    assert a != b and 'branch-token' not in a
    assert secretbox.unseal(a, purpose='x:1') == 'branch-token'
    assert secretbox.seal('', purpose='x') == '' and secretbox.unseal('', purpose='x') == ''


def test_purpose_is_bound():
    sealed = secretbox.seal('secret', purpose='stack:sultan:branch_token')
    with pytest.raises(secretbox.SecretError):
        secretbox.unseal(sealed, purpose='stack:other:branch_token')


def test_tampering_is_detected():
    version, key_id, nonce, ciphertext = secretbox.seal('secret', purpose='p').split(':')
    flipped = ciphertext[:-2] + ('A' if ciphertext[-2] != 'A' else 'B') + ciphertext[-1]
    with pytest.raises(secretbox.SecretError):
        secretbox.unseal(':'.join((version, key_id, nonce, flipped)), purpose='p')
    with pytest.raises(secretbox.SecretError):
        secretbox.unseal('garbage', purpose='p')


def test_dedicated_key_and_rotation():
    first, second = secretbox.new_key(), secretbox.new_key()
    with override_settings(CONTROL_SECRETS_KEY=first):
        sealed = secretbox.seal('old', purpose='p')
        derived_sealed = None
    with override_settings(CONTROL_SECRETS_KEY=''):
        derived_sealed = secretbox.seal('from secret key', purpose='p')
    with override_settings(CONTROL_SECRETS_KEY=second, CONTROL_SECRETS_OLD_KEYS=[first]):
        assert secretbox.unseal(sealed, purpose='p') == 'old'
        # Values sealed before a dedicated key existed stay readable.
        assert secretbox.unseal(derived_sealed, purpose='p') == 'from secret key'
        assert secretbox.seal('new', purpose='p').split(':')[1] != sealed.split(':')[1]
    with override_settings(CONTROL_SECRETS_KEY=second, CONTROL_SECRETS_OLD_KEYS=[]):
        with pytest.raises(secretbox.SecretError):
            secretbox.unseal(sealed, purpose='p')


def test_bad_key_is_a_configuration_error():
    with override_settings(CONTROL_SECRETS_KEY='too-short'):
        with pytest.raises(ImproperlyConfigured):
            secretbox.seal('x', purpose='p')


def test_generate_command(capsys):
    call_command('generate_secrets_key')
    key = capsys.readouterr().out.strip()
    with override_settings(CONTROL_SECRETS_KEY=key):
        assert secretbox.unseal(secretbox.seal('ok', purpose='p'), purpose='p') == 'ok'
