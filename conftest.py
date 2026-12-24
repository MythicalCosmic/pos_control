import os

import django
import pytest

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'pos_control_center.settings')
os.environ.setdefault('DEBUG', 'True')
os.environ.setdefault('SECRET_KEY', 'pytest-control-center-key')

django.setup()


@pytest.fixture
def invite_code(db):
    """Unbound invite code — any email / org name can redeem it."""
    from tenants.models import InviteCode
    return InviteCode.objects.create()


@pytest.fixture
def bound_invite_code(db):
    """Invite pre-bound to a specific customer — redemption must match."""
    from tenants.models import InviteCode
    return InviteCode.objects.create(
        intended_email='plov@example.com',
        intended_org_name='Plov Plus',
    )


class VendorClient:
    """Test helper: a logged-in vendor API client (bearer token added)."""

    def __init__(self, client, token):
        self.client = client
        self.token = token

    def _headers(self, key=None, extra=None):
        headers = {'HTTP_AUTHORIZATION': f'Bearer {self.token}'}
        if key:
            headers['HTTP_IDEMPOTENCY_KEY'] = key
        headers.update(extra or {})
        return headers

    def get(self, path, **extra):
        return self.client.get(f'/api/admin{path}', **self._headers(extra=extra))

    def send(self, method, path, body=None, *, key=None, **extra):
        import json as _json
        return getattr(self.client, method)(
            f'/api/admin{path}', data=_json.dumps(body or {}),
            content_type='application/json', **self._headers(key, extra),
        )

    def post(self, path, body=None, **kw):
        return self.send('post', path, body, **kw)

    def patch(self, path, body=None, **kw):
        return self.send('patch', path, body, **kw)

    def delete(self, path, body=None, **kw):
        return self.send('delete', path, body, **kw)

    def upload(self, path, data, *, key=None):
        return self.client.post(f'/api/admin{path}', data=data, **self._headers(key))


def _login(username, password):
    import json as _json
    from django.test import Client
    client = Client()
    response = client.post('/api/admin/auth/login',
                           data=_json.dumps({'username': username, 'password': password}),
                           content_type='application/json')
    assert response.status_code == 200, response.content
    return VendorClient(client, response.json()['data']['access_token'])


@pytest.fixture
def vendor(db):
    """A superuser vendor session."""
    from django.contrib.auth.models import User
    User.objects.create_superuser(username='owner', password='a long enough secret 1',
                                  email='owner@example.com', first_name='Owner')
    return _login('owner', 'a long enough secret 1')


@pytest.fixture
def reader(db):
    """A staff session without any write permission."""
    from django.contrib.auth.models import User
    User.objects.create_user(username='reader', password='a long enough secret 2',
                             is_staff=True)
    return _login('reader', 'a long enough secret 2')


@pytest.fixture
def plans(db):
    """The live catalog: Basic 150k, Pro 350k, Enterprise 750k so'm / 30 d."""
    from decimal import Decimal
    from billing.models import SubscriptionPlan
    rows = {}
    for order, (code, name, price) in enumerate(
            (('basic', 'Basic', '150000'), ('pro', 'Pro', '350000'),
             ('enterprise', 'Enterprise', '750000')), start=1):
        rows[code] = SubscriptionPlan.objects.create(
            code=code, name=name, price=Decimal(price), period_days=30, warn_days=3,
            grace_days=3, sort_order=order * 10,
        )
    return rows


@pytest.fixture
def files_root(tmp_path, settings):
    """Large files (installers, releases) go to a temporary folder."""
    settings.CONTROL_FILES_ROOT = tmp_path / 'files'
    return settings.CONTROL_FILES_ROOT
