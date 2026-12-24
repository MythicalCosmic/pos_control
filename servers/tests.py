"""Servers, cloud stacks, the agent protocol and the agent script."""
import importlib.util
import json
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest import mock

import pytest
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.utils import timezone

from licenses.models import ControlEvent
from servers.models import AgentJob, CloudStack, Server
from servers.services import agent_sha256
from tenants.models import Tenant


AGENT_FILE = Path(__file__).resolve().parent / 'agent' / 'alpha_pos_agent.py'
spec = importlib.util.spec_from_file_location('alpha_pos_agent', AGENT_FILE)
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


def agent_post(path, body=None, token=None):
    headers = {'HTTP_AUTHORIZATION': f'Bearer {token}'} if token else {}
    return Client().post(f'/api/agent/{path}', data=json.dumps(body or {}),
                         content_type='application/json', **headers)


@pytest.fixture
def tenant(db):
    return Tenant.objects.create(org_name='Sultan Tandir', email='sultantandir@alpha.local',
                                 slug='sultan-tandir', time_zone='Europe/Istanbul')


@pytest.fixture
def server(vendor):
    response = vendor.post('/servers', {
        'name': 'Smart Food VPS', 'provider': 'contabo', 'host': '169.58.114.63',
        'settings': {'caddy_file': '/root/alpha_pos_server/caddy/Caddyfile',
                     'caddy_container': 'caddy-caddy-1'},
    })
    assert response.status_code == 201, response.content
    return Server.objects.get(pk=response.json()['data']['id'])


def enrolled(vendor, server):
    command = vendor.post(f'/servers/{server.pk}/enroll').json()['data']['command']
    raw = command.rsplit(' ', 1)[-1]
    answer = agent_post('enroll', {'enroll_token': raw, 'facts': {'hostname': 'vmi1', 'agent': '1.0.0',
                                                                 'docker': '27.3.1', 'cpus': 8}})
    assert answer.status_code == 200, answer.content
    return answer.json()['data']['agent_token']


@pytest.mark.django_db
class TestServersAndEnrollment:
    def test_create_validation(self, vendor):
        assert vendor.post('/servers', {'name': '', 'host': '1.2.3.4'}).status_code == 422
        assert vendor.post('/servers', {'name': 'x', 'host': 'bad host!'}).status_code == 422
        assert vendor.post('/servers', {'name': 'x', 'host': '1.2.3.4',
                                        'settings': {'caddy_file': 'relative/path'}}).status_code == 422
        assert vendor.post('/servers', {'name': 'x', 'host': '1.2.3.4',
                                        'settings': {'rm_rf': '/'}}).status_code == 422

    def test_enroll_command_is_single_use_and_stores_only_hashes(self, vendor, server):
        data = vendor.post(f'/servers/{server.pk}/enroll').json()['data']
        assert data['command'].startswith('curl -fsSL http://testserver/api/agent/install.sh | sudo bash -s -- ')
        raw = data['command'].rsplit(' ', 1)[-1]
        assert vendor.get(f'/servers/{server.pk}').json()['data']['agent']['state'] == 'not_enrolled'
        first = agent_post('enroll', {'enroll_token': raw, 'facts': {'hostname': 'vmi1'}})
        assert first.status_code == 200
        token = first.json()['data']['agent_token']
        assert agent_post('enroll', {'enroll_token': raw}).status_code == 401
        with connection.cursor() as cursor:
            cursor.execute('SELECT agent_token_hash, enroll_token_hash FROM servers_server')
            stored = cursor.fetchone()
        assert token not in stored and raw not in stored
        info = vendor.get(f'/servers/{server.pk}').json()['data']['agent']
        assert info['state'] == 'online' and info['facts']['hostname'] == 'vmi1'
        assert ControlEvent.objects.filter(action='AGENT_ENROLLED').count() == 1

    def test_install_script_pins_the_agent(self, vendor):
        script = Client().get('/api/agent/install.sh').content.decode()
        assert 'CONTROL_URL="http://testserver"' in script
        assert agent_sha256() in script
        assert 'systemctl enable alpha-pos-agent' in script
        body = Client().get('/api/agent/agent.py')
        assert body['X-Content-SHA256'] == agent_sha256()

    def test_agent_needs_its_token(self, db):
        assert agent_post('poll', {}).status_code == 401
        assert agent_post('poll', {}, token='made-up').status_code == 401


@pytest.mark.django_db
class TestStacksAndJobs:
    def _stack(self, vendor, tenant, server, **extra):
        body = {'tenant_id': tenant.pk, 'server_id': server.pk, 'slug': 'sultan',
                'server_image': 'alpha_pos_server:sultan-tz-6c112ba',
                'admin_email': 'admin@sultantandir.local', 'panel_image': 'alpha-pos-panel:16d736f'}
        body.update(extra)
        return vendor.post('/stacks', body)

    def test_provision_flow(self, vendor, tenant, server):
        token = enrolled(vendor, server)
        response = self._stack(vendor, tenant, server)
        assert response.status_code == 201, response.content
        stack, job = response.json()['data']['stack'], response.json()['data']['job']
        assert stack['api_domain'] == 'sultan-pos.169.58.114.63.nip.io'
        assert stack['panel_domain'] == 'sultan-panel.169.58.114.63.nip.io'
        assert stack['branch_id'] == 'sultan-main' and stack['status'] == 'provisioning'
        assert stack['time_zone'] == 'Europe/Istanbul'
        assert 'secrets' not in json.dumps(job['params'])

        polled = agent_post('poll', {'facts': {'hostname': 'vmi1'}}, token).json()['data']['job']
        assert polled['kind'] == 'provision_stack' and polled['id'] == job['id']
        assert len(polled['secrets']['branch_token']) >= 32
        assert polled['settings']['caddy_container'] == 'caddy-caddy-1'
        # Handed out once: nothing else is queued for this server.
        assert AgentJob.objects.filter(status='queued').count() == 0

    def test_job_lifecycle_with_logs_and_finish(self, vendor, tenant, server):
        token = enrolled(vendor, server)
        created = self._stack(vendor, tenant, server).json()['data']
        job_id = created['job']['id']
        payload = agent_post('poll', {}, token).json()['data']['job']
        assert payload['id'] == job_id
        assert agent_post(f'jobs/{job_id}/log', {'lines': [
            {'seq': 1, 'stream': 'step', 'text': '1. Stack folder'},
            {'seq': 2, 'stream': 'out', 'text': 'ok'},
            {'seq': 2, 'stream': 'out', 'text': 'duplicate'},
        ]}, token).json()['data'] == {'cancel': False, 'open': True}
        page = vendor.get(f'/jobs/{job_id}?after=0').json()['data']
        assert [line['text'] for line in page['lines']] == ['1. Stack folder', 'ok']
        assert page['next_after'] == 2 and page['job']['status'] == 'running'
        assert vendor.get(f'/jobs/{job_id}?after=2').json()['data']['lines'] == []
        finish = agent_post(f'jobs/{job_id}/finish', {
            'status': 'succeeded', 'exit_code': 0,
            'result': {'version': 'ok 6c112ba-sultan', 'health': {'status': 'ok', 'response_ms': 210,
                                                                  'version': 'ok 6c112ba-sultan'}},
        }, token)
        assert finish.status_code == 200
        stack = CloudStack.objects.get(pk=created['stack']['id'])
        job = AgentJob.objects.get(pk=job_id)
        assert stack.status == 'ready' and stack.health_status == 'ok' and stack.response_ms == 210
        assert job.secrets_sealed == '' and job.status == 'succeeded'
        assert ControlEvent.objects.filter(action='JOB_FINISH').count() == 1
        # Install codes can now carry this stack's sync settings.
        code = vendor.post('/install-codes', {'tenant_id': tenant.pk, 'cloud': {'stack_id': stack.pk}})
        assert code.json()['data']['cloud']['branch_id'] == 'sultan-main'

    def test_stack_actions(self, vendor, tenant, server):
        token = enrolled(vendor, server)
        created = self._stack(vendor, tenant, server).json()['data']
        stack_id = created['stack']['id']
        assert vendor.post(f'/stacks/{stack_id}/jobs', {'kind': 'health'}).json()['code'] == 'job_running'
        agent_post('poll', {}, token)
        agent_post(f"jobs/{created['job']['id']}/finish", {'status': 'failed', 'error': 'no docker'}, token)
        assert CloudStack.objects.get(pk=stack_id).status == 'failed'
        CloudStack.objects.filter(pk=stack_id).update(status='ready')
        assert vendor.post(f'/stacks/{stack_id}/jobs', {'kind': 'rm -rf'}).status_code == 422
        assert vendor.post(f'/stacks/{stack_id}/jobs', {'kind': 'upgrade_stack',
                                                        'params': {'server_image': 'bad image'}}).status_code == 422
        upgrade = vendor.post(f'/stacks/{stack_id}/jobs', {
            'kind': 'upgrade_stack', 'params': {'server_image': 'alpha_pos_server:a4ce2e8'}})
        assert upgrade.status_code == 201
        polled = agent_post('poll', {}, token).json()['data']['job']
        assert polled['params']['server_image'] == 'alpha_pos_server:a4ce2e8'
        assert CloudStack.objects.get(pk=stack_id).status == 'upgrading'
        agent_post(f"jobs/{polled['id']}/finish", {'status': 'succeeded', 'result': {
            'image': 'alpha_pos_server:a4ce2e8', 'health': {'status': 'ok', 'response_ms': 3000}}}, token)
        stack = CloudStack.objects.get(pk=stack_id)
        assert stack.server_image == 'alpha_pos_server:a4ce2e8' and stack.health_status == 'slow'
        backup = vendor.post(f'/stacks/{stack_id}/jobs', {'kind': 'backup_stack'}).json()['data']
        agent_post('poll', {}, token)
        agent_post(f"jobs/{backup['id']}/finish", {'status': 'succeeded', 'result': {
            'backup': {'path': '/root/sultan-pos/backups/backup-1.dump', 'size': 5000, 'sha256': 'ab'}}},
            token)
        assert CloudStack.objects.get(pk=stack_id).last_backup_at is not None

    def test_agent_restart_fails_the_running_job(self, vendor, tenant, server):
        token = enrolled(vendor, server)
        created = self._stack(vendor, tenant, server).json()['data']
        agent_post('poll', {}, token)  # claimed
        agent_post('poll', {}, token)  # the agent came back without finishing it
        job = AgentJob.objects.get(pk=created['job']['id'])
        assert job.status == 'failed' and 'restarted' in job.error

    def test_cancel(self, vendor, tenant, server):
        token = enrolled(vendor, server)
        created = self._stack(vendor, tenant, server).json()['data']
        cancelled = vendor.post(f"/jobs/{created['job']['id']}/cancel").json()['data']
        assert cancelled['status'] == 'cancelled'
        assert agent_post('poll', {}, token).json()['data']['job'] is None
        assert CloudStack.objects.get(pk=created['stack']['id']).status == 'failed'

    def test_running_job_is_asked_to_stop(self, vendor, tenant, server):
        token = enrolled(vendor, server)
        created = self._stack(vendor, tenant, server).json()['data']
        agent_post('poll', {}, token)
        vendor.post(f"/jobs/{created['job']['id']}/cancel")
        answer = agent_post(f"jobs/{created['job']['id']}/log",
                            {'lines': [{'seq': 1, 'text': 'x'}]}, token).json()['data']
        assert answer['cancel'] is True

    def test_another_server_cannot_touch_the_job(self, vendor, tenant, server):
        token = enrolled(vendor, server)
        other = Server.objects.create(name='Other', host='1.2.3.4')
        other_token = enrolled(vendor, other)
        created = self._stack(vendor, tenant, server).json()['data']
        assert agent_post('poll', {}, other_token).json()['data']['job'] is None
        assert agent_post(f"jobs/{created['job']['id']}/finish", {'status': 'succeeded'},
                          other_token).status_code == 404
        assert agent_post('poll', {}, token).json()['data']['job'] is not None

    def test_stack_validation(self, vendor, tenant, server):
        assert self._stack(vendor, tenant, server, slug='Bad_Slug').status_code == 422
        assert self._stack(vendor, tenant, server, server_image='rm -rf /').status_code == 422
        assert self._stack(vendor, tenant, server, admin_email='nope').status_code == 422
        assert self._stack(vendor, tenant, server, time_zone='Mars/Base; rm').status_code == 422
        assert self._stack(vendor, tenant, server).status_code == 201
        assert self._stack(vendor, tenant, server).status_code == 422  # slug taken

    def test_reveal_needs_permission_and_is_audited(self, vendor, reader, tenant, server):
        stack_id = self._stack(vendor, tenant, server).json()['data']['stack']['id']
        assert reader.post(f'/stacks/{stack_id}/reveal').status_code == 403
        data = vendor.post(f'/stacks/{stack_id}/reveal').json()['data']
        assert data['admin_email'] == 'admin@sultantandir.local'
        assert len(data['admin_password']) >= 20 and len(data['branch_token']) >= 32
        assert ControlEvent.objects.filter(action='STACK_REVEAL').count() == 1
        with connection.cursor() as cursor:
            cursor.execute('SELECT admin_password_sealed, branch_token_sealed FROM servers_cloudstack')
            sealed = ' '.join(cursor.fetchone())
        assert data['admin_password'] not in sealed and data['branch_token'] not in sealed


@pytest.mark.django_db
class TestCommands:
    def test_check_stacks_records_health(self, vendor, tenant, server):
        stack = CloudStack.objects.create(
            tenant=tenant, server=server, slug='sultan', compose_project='sultan_cloud',
            stack_dir='/root/sultan-pos', api_domain='sultan-pos.169.58.114.63.nip.io',
            server_image='alpha_pos_server:x', branch_id='b', admin_email='a@b.local',
            status=CloudStack.Status.READY)

        class Answer:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _n):
                return b'ok 6c112ba-sultan'

        with mock.patch('servers.services.urllib.request.urlopen', return_value=Answer()):
            call_command('check_stacks', stdout=StringIO())
        stack.refresh_from_db()
        assert stack.health_status == 'ok' and stack.version_text == 'ok 6c112ba-sultan'
        with mock.patch('servers.services.urllib.request.urlopen', side_effect=OSError('refused')):
            call_command('check_stacks', stdout=StringIO())
        stack.refresh_from_db()
        assert stack.health_status == 'down' and 'refused' in stack.health_detail

    def test_queue_due_backups(self, vendor, tenant, server):
        stack = CloudStack.objects.create(
            tenant=tenant, server=server, slug='sultan', compose_project='sultan_cloud',
            stack_dir='/root/sultan-pos', api_domain='sultan-pos.169.58.114.63.nip.io',
            server_image='alpha_pos_server:x', branch_id='b', admin_email='a@b.local',
            status=CloudStack.Status.READY, last_backup_at=timezone.now() - timedelta(hours=30))
        call_command('queue_due_jobs', stdout=StringIO())
        call_command('queue_due_jobs', stdout=StringIO())
        assert AgentJob.objects.filter(stack=stack, kind='backup_stack').count() == 1


class TestAgentScript:
    params = {'slug': 'sultan', 'compose_project': 'sultan_tandir_cloud',
              'stack_dir': '/root/sultan-tandir-pos', 'api_domain': 'sultan-pos.169.58.114.63.nip.io',
              'panel_domain': 'sultan-panel.169.58.114.63.nip.io',
              'server_image': 'alpha_pos_server:sultan-tz-6c112ba', 'admin_email': 'admin@sultan.local',
              'branch_id': 'sultan-tandir-main', 'time_zone': 'Europe/Istanbul', 'org_name': 'Sultan Tandir'}

    def test_compose_matches_the_recipe(self):
        text = agent.compose_text('sultan', 'sultan_tandir_cloud')
        assert 'name: sultan_tandir_cloud' in text
        for service in ('db:', 'redis:', 'media_init:', 'web:'):
            assert f'  {service}' in text
        assert 'aliases: [sultan-web]' in text and 'external: true' in text
        assert 'ports:' not in text  # no host ports: only Caddy on the edge network

    def test_env_has_fresh_secrets_and_the_branch_map(self):
        secrets_in = {'branch_token': 'T' * 40, 'admin_password': 'P' * 24}
        first = agent.env_text(self.params, secrets_in)
        second = agent.env_text(self.params, secrets_in)
        values = dict(line.split('=', 1) for line in first.splitlines() if '=' in line and not line.startswith('#'))
        assert values['TZ'] == 'Europe/Istanbul'
        assert values['BRANCH_TOKEN_MAP'] == json.dumps({'T' * 40: 'sultan-tandir-main'}, separators=(',', ':'))
        assert values['ALPHA_POS_IMAGE'] == 'alpha_pos_server:sultan-tz-6c112ba'
        assert 'sultan-pos.169.58.114.63.nip.io' in values['ALLOWED_HOSTS']
        assert first.split('SECRET_KEY=')[1].split()[0] != second.split('SECRET_KEY=')[1].split()[0]

    def test_caddy_block_replaces_only_its_own_block(self):
        existing = 'pos.smartfood.work {\n\treverse_proxy web:8000\n}\n'
        block = agent.caddy_block('sultan', 'sultan-pos.x.nip.io', 'sultan-panel.x.nip.io')
        once = agent.caddy_with_block(existing, 'sultan', block)
        twice = agent.caddy_with_block(once, 'sultan', block)
        assert once == twice
        assert once.startswith(existing.rstrip('\n'))
        assert once.count('# BEGIN alpha-pos sultan') == 1
        assert 'reverse_proxy sultan-web:8000' in once and 'reverse_proxy sultan-admin-panel:80' in once

    def test_parameters_are_checked_again(self):
        with pytest.raises(agent.JobError):
            agent.need({'slug': 'x; rm -rf /'}, 'slug', agent.SLUG_RE)
        with pytest.raises(agent.JobError):
            agent.stack_dir_for({'stack_dir': '/etc/passwd'}, {'stacks_root': '/root'})
        with pytest.raises(agent.JobError):
            agent.stack_dir_for({'stack_dir': '/root/../etc'}, {'stacks_root': '/root'})
        with pytest.raises(agent.JobError):
            agent.stack_dir_for({'stack_dir': '/root'}, {'stacks_root': '/root'})
        assert agent.stack_dir_for({'stack_dir': '/root/sultan-pos'}, {'stacks_root': '/root'}) == '/root/sultan-pos'

    def test_unknown_jobs_are_refused_and_logs_are_redacted(self):
        sent = []

        class Control:
            def post(self, path, body, timeout=30):
                sent.append((path, body))
                return {'data': {}}

        status = agent.run_job(Control(), {'id': 7, 'kind': 'shell', 'params': {},
                                           'secrets': {'branch_token': 'super-secret-token-123'}})
        assert status == 'failed'
        finish = [body for path, body in sent if path.endswith('/finish')][0]
        assert 'does not run "shell"' in finish['error']
        job = agent.Job(Control(), {'id': 8, 'kind': 'health', 'secrets': {'t': 'super-secret-token-123'}})
        job.log('token=super-secret-token-123')
        job.flush()
        logged = [body for path, body in sent if path.endswith('/8/log')][0]['lines'][0]['text']
        assert 'super-secret' not in logged


@pytest.mark.django_db
def test_adopt_a_stack_set_up_by_hand(vendor, tenant, server):
    response = vendor.post('/stacks', {
        'tenant_id': tenant.pk, 'server_id': server.pk, 'slug': 'sultan', 'adopt': True,
        'stack_dir': '/root/sultan-tandir-pos', 'compose_project': 'sultan_tandir_cloud',
        'api_domain': 'sultan-pos.169.58.114.63.nip.io', 'branch_id': 'sultan-tandir-main',
        'branch_token': 'A' * 43, 'server_image': 'alpha_pos_server:sultan-tz-6c112ba',
        'admin_email': 'admin@sultantandir.local'})
    assert response.status_code == 201, response.content
    data = response.json()['data']
    assert data['job'] is None and data['stack']['status'] == 'ready'
    assert data['stack']['stack_dir'] == '/root/sultan-tandir-pos'
    assert not AgentJob.objects.exists()
    assert vendor.post(f"/stacks/{data['stack']['id']}/reveal").json()['data']['branch_token'] == 'A' * 43
    bad = vendor.post('/stacks', {
        'tenant_id': tenant.pk, 'server_id': server.pk, 'slug': 'other', 'adopt': True,
        'stack_dir': '/etc', 'compose_project': 'x', 'server_image': 'alpha_pos_server:x',
        'admin_email': 'a@b.local'})
    assert bad.status_code == 422 and {'stack_dir', 'compose_project'} <= set(bad.json()['errors'])

