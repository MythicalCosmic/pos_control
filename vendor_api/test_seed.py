"""manage.py seed_demo: a realistic local fleet, never on a live server."""
import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings

from tenants.models import Tenant


pytestmark = pytest.mark.django_db


@override_settings(DEBUG=False)
def test_refuses_without_debug():
    with pytest.raises(CommandError):
        call_command('seed_demo')


@override_settings(DEBUG=True)
def test_seeds_the_live_numbering(files_root, vendor):
    Tenant.objects.all().delete()
    call_command('seed_demo', '--password', 'another-long-pass-1')
    assert set(Tenant.objects.values_list('pk', flat=True)) == {4, 5, 6, 8}
    rows = {r['org_name']: r for r in vendor.get('/restaurants').json()['results']}
    assert rows['Smart Food']['chips'] == ['OK']
    assert 'TILLS_OFFLINE' in rows['Şehir Cafe']['chips']
    assert rows['Sultan Tandir']['brand']['published_version'] == 1
    # A restaurant made afterwards gets a fresh id (the sequences follow the seed).
    assert Tenant.objects.create(org_name='New', email='new@alpha.local').pk > 8
    with pytest.raises(CommandError):
        call_command('seed_demo')
