"""The agent and the control center together: the real agent code runs a
provision and an upgrade against the real /api/agent endpoints, with a fake
`docker` on PATH that records what it was asked to do."""
import json
import os
import stat
from pathlib import Path

import pytest
from django.test import Client

from servers.models import AgentJob, CloudStack, Server
from servers.tests import agent, enrolled
from tenants.models import Tenant


FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
log = os.environ['FAKE_DOCKER_LOG']
with open(log, 'a') as f:
    f.write(json.dumps(sys.argv[1:]) + '\n')
args = sys.argv[1:]
if 'exec' in args and 'pg_dump' in args:
    sys.stdout.buffer.write(b'PGDMP' + b'x' * 4096)
elif 'exec' in args and 'curl' in args:
    print(os.environ.get('FAKE_HEALTHZ', 'ok fake-sha'))
elif args[:2] == ['version', '--format']:
    print('27.3.1')
if os.environ.get('FAKE_FAIL') and os.environ['FAKE_FAIL'] in ' '.join(args):
    sys.exit(1)
sys.exit(0)
'''


class AgentClient:
    """The agent's Control object, routed into the Django test client."""

    def __init__(self, token):
        self.token = token
        self.client = Client()

    def post(self, path, body, timeout=30):
        response = self.client.post(path, data=json.dumps(body), content_type='application/json',
                                    HTTP_AUTHORIZATION=f'Bearer {self.token}')
        assert response.status_code == 200, (path, response.content)
        return response.json()


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    docker = bin_dir / 'docker'
    docker.write_text(FAKE_DOCKER)
    docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / 'docker.log'
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
    monkeypatch.setenv('FAKE_DOCKER_LOG', str(log))
    monkeypatch.setattr(agent, 'public_check', lambda job, domain, attempts=20: {
        'status': 'ok', 'response_ms': 180, 'version': 'ok fake-sha'})
    monkeypatch.setattr(agent.time, 'sleep', lambda s: None)

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return calls


@pytest.mark.django_db
def test_provision_then_upgrade_end_to_end(vendor, tmp_path, fake_docker, monkeypatch):
    stacks_root = tmp_path / 'root'
    stacks_root.mkdir()
    caddy_file = tmp_path / 'Caddyfile'
    caddy_file.write_text('pos.smartfood.work {\n\treverse_proxy web:8000\n}\n')
    tenant = Tenant.objects.create(org_name='Sultan Tandir', email='sultantandir@alpha.local',
                                   slug='sultan-tandir', time_zone='Europe/Istanbul')
    server = Server.objects.create(name='VPS', host='169.58.114.63', config={
        'caddy_file': str(caddy_file), 'caddy_container': 'caddy-caddy-1',
        'stacks_root': str(stacks_root), 'edge_network': 'edge'})
    token = enrolled(vendor, server)
    created = vendor.post('/stacks', {
        'tenant_id': tenant.pk, 'server_id': server.pk, 'slug': 'sultan',
        'server_image': 'alpha_pos_server:sultan-tz-6c112ba', 'admin_email': 'admin@sultantandir.local',
        'panel_image': 'alpha-pos-panel:16d736f'}).json()['data']
    control = AgentClient(token)

    payload = control.post('/api/agent/poll', {})['data']['job']
    assert agent.run_job(control, payload) == 'succeeded'

    stack = CloudStack.objects.get(pk=created['stack']['id'])
    job = AgentJob.objects.get(pk=created['job']['id'])
    assert job.status == 'succeeded', job.error
    assert stack.status == 'ready' and stack.health_status == 'ok'
    assert job.secrets_sealed == ''
    stack_dir = stacks_root / 'sultan-pos'
    env = (stack_dir / '.env').read_text()
    assert oct((stack_dir / '.env').stat().st_mode & 0o777) == '0o600'
    assert 'TZ=Europe/Istanbul' in env and 'ALPHA_POS_IMAGE=alpha_pos_server:sultan-tz-6c112ba' in env
    revealed = vendor.post(f"/stacks/{stack.pk}/reveal").json()['data']
    assert f"DESKTOP_BRANCH_TOKEN={revealed['branch_token']}" in env
    assert f"ALPHA_POS_ADMIN_PASSWORD={revealed['admin_password']}" in env
    assert 'aliases: [sultan-web]' in (stack_dir / 'docker-compose.yaml').read_text()
    caddy = caddy_file.read_text()
    assert caddy.startswith('pos.smartfood.work {')
    assert 'sultan-pos.169.58.114.63.nip.io {' in caddy and 'reverse_proxy sultan-admin-panel:80' in caddy
    calls = fake_docker()
    flat = [' '.join(c) for c in calls]
    assert any('activate_offline --email vendor@local --org Sultan Tandir --perpetual' in c for c in flat)
    assert any(c.endswith('manage.py bootstrap_admin') for c in flat)
    assert any('caddy validate --config - --adapter caddyfile' in c for c in flat)
    assert any('caddy reload --config /etc/caddy/Caddyfile' in c for c in flat)
    assert any(c.startswith('run -d --name sultan-admin-panel') and 'API_UPSTREAM=sultan-web:8000' in c
               for c in flat)
    # The log streamed to the control center, secrets redacted.
    lines = vendor.get(f"/jobs/{job.pk}?after=0").json()['data']['lines']
    texts = '\n'.join(line['text'] for line in lines)
    assert '8. Health check' in texts and revealed['branch_token'] not in texts
    assert sum(line['stream'] == 'step' for line in lines) >= 8

    # Upgrade, the health check fails → rolled back to the old image + DB restore.
    up = vendor.post(f'/stacks/{stack.pk}/jobs', {
        'kind': 'upgrade_stack', 'params': {'server_image': 'alpha_pos_server:a4ce2e8'}}).json()['data']
    payload = control.post('/api/agent/poll', {})['data']['job']
    monkeypatch.setattr(agent, 'wait_web', _fail_once())
    assert agent.run_job(control, payload) == 'failed'
    job = AgentJob.objects.get(pk=up['id'])
    assert 'rolled back' in job.error
    assert 'ALPHA_POS_IMAGE=alpha_pos_server:sultan-tz-6c112ba' in (stack_dir / '.env').read_text()
    assert any('pg_restore' in ' '.join(c) for c in fake_docker())
    stack.refresh_from_db()
    assert stack.server_image == 'alpha_pos_server:sultan-tz-6c112ba' and stack.status == 'ready'
    assert list((stack_dir / 'backups').glob('pre-upgrade-*.dump'))


def _fail_once():
    state = {'calls': 0}

    def wait(job, stack_dir, project, seconds=240):
        state['calls'] += 1
        if state['calls'] == 1:
            raise agent.JobError('The server did not answer /healthz in time.')
        return 'ok fake-sha'
    return wait


@pytest.mark.django_db
def test_refuses_to_overwrite_an_existing_stack(vendor, tmp_path, fake_docker):
    stacks_root = tmp_path / 'root'
    (stacks_root / 'sultan-pos').mkdir(parents=True)
    (stacks_root / 'sultan-pos' / '.env').write_text('SECRET_KEY=keep-me\n')
    tenant = Tenant.objects.create(org_name='Sultan', email='s@alpha.local')
    server = Server.objects.create(name='VPS', host='1.2.3.4', config={'stacks_root': str(stacks_root)})
    token = enrolled(vendor, server)
    vendor.post('/stacks', {'tenant_id': tenant.pk, 'server_id': server.pk, 'slug': 'sultan',
                            'server_image': 'alpha_pos_server:x', 'admin_email': 'a@b.local'})
    control = AgentClient(token)
    payload = control.post('/api/agent/poll', {})['data']['job']
    assert agent.run_job(control, payload) == 'failed'
    assert (stacks_root / 'sultan-pos' / '.env').read_text() == 'SECRET_KEY=keep-me\n'
    assert 'already holds a stack' in AgentJob.objects.get().error
    assert fake_docker() == []
    assert Path(stacks_root / 'sultan-pos' / '.env').exists()
