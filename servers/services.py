"""Servers, stacks and agent jobs: validation, serialization, the agent
protocol, and what a finished job changes."""
import hashlib
import re
import time
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from servers.models import AgentJob, AgentJobLog, CloudStack, Server
from vendor_api.secretbox import digest, seal, token, unseal
from vendor_api.serializers import actor_data, iso, tenant_ref


AGENT_PATH = Path(__file__).resolve().parent / 'agent' / 'alpha_pos_agent.py'
ENROLL_HOURS = 24
ONLINE_SECONDS = 120
LATE_SECONDS = 15 * 60
POLL_SECONDS = 10

# Same patterns the agent enforces (servers/agent/alpha_pos_agent.py).
SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,38}[a-z0-9]$')
PROJECT_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{1,59}$')
DOMAIN_RE = re.compile(r'^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$')
IMAGE_RE = re.compile(r'^[a-z0-9][a-z0-9._/-]{0,200}(:[A-Za-z0-9._-]{1,128})?(@sha256:[0-9a-f]{64})?$')
TZ_RE = re.compile(r'^[A-Za-z_]{1,32}(/[A-Za-z0-9_+-]{1,32}){0,2}$')
PATH_RE = re.compile(r'^/[A-Za-z0-9._/-]{1,250}$')
BRANCH_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$')  # = the engine's rule
CONTAINER_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
ORG_RE = re.compile(r'^[^\x00-\x1f\'"`$\\]{1,200}$')
HOST_RE = re.compile(r'^[A-Za-z0-9.:-]{2,255}$')
SETTINGS_KEYS = {'caddy_file': PATH_RE, 'caddy_container': CONTAINER_RE,
                 'stacks_root': PATH_RE, 'edge_network': CONTAINER_RE}
DEFAULT_SETTINGS = {'caddy_file': '', 'caddy_container': '', 'stacks_root': '/root',
                    'edge_network': 'edge'}
STACK_JOBS = (AgentJob.Kind.UPGRADE_STACK, AgentJob.Kind.BACKUP_STACK, AgentJob.Kind.HEALTH,
              AgentJob.Kind.RESTART_STACK)


class ServerInputError(Exception):
    def __init__(self, errors):
        super().__init__('Validation failed.')
        self.errors = errors


def agent_sha256():
    return hashlib.sha256(AGENT_PATH.read_bytes()).hexdigest()


def server_settings(server):
    merged = dict(DEFAULT_SETTINGS)
    merged.update({k: v for k, v in (server.config or {}).items() if k in SETTINGS_KEYS})
    return merged


def clean_settings(value):
    if value in (None, ''):
        return {}
    if not isinstance(value, dict):
        raise ServerInputError({'settings': 'settings must be an object.'})
    cleaned, errors = {}, {}
    for key, item in value.items():
        pattern = SETTINGS_KEYS.get(key)
        if pattern is None:
            errors[key] = 'Unknown setting.'
        elif item in ('', None):
            cleaned[key] = ''
        elif not isinstance(item, str) or not pattern.match(item):
            errors[key] = 'Invalid value.'
        else:
            cleaned[key] = item
    if errors:
        raise ServerInputError({'settings': errors})
    return cleaned


def agent_state(server, *, now=None):
    if not server.agent_token_hash:
        return 'not_enrolled'
    if not server.last_seen_at:
        return 'offline'
    age = ((now or timezone.now()) - server.last_seen_at).total_seconds()
    if age <= ONLINE_SECONDS:
        return 'online'
    if age <= LATE_SECONDS:
        return 'late'
    return 'offline'


def server_ref(server):
    return {'id': server.pk, 'name': server.name, 'host': server.host}


def server_data(server, *, now=None):
    return {
        'id': server.pk,
        'name': server.name,
        'provider': server.provider,
        'host': server.host,
        'notes': server.notes,
        'agent': {
            'state': agent_state(server, now=now),
            'enrolled_at': iso(server.enrolled_at),
            'last_seen_at': iso(server.last_seen_at),
            'version': server.agent_version,
            'facts': server.facts or {},
            'enroll_pending': bool(server.enroll_token_hash and server.enroll_expires_at
                                   and server.enroll_expires_at > (now or timezone.now())),
        },
        'settings': server_settings(server),
        'stacks': server.stacks.count(),
        'created_at': iso(server.created_at),
    }


def job_short(job):
    if job is None:
        return None
    return {'id': job.pk, 'kind': job.kind, 'status': job.status,
            'created_at': iso(job.created_at), 'finished_at': iso(job.finished_at)}


def job_data(job):
    return {
        'id': job.pk,
        'kind': job.kind,
        'status': job.status,
        'server': server_ref(job.server),
        'stack': {'id': job.stack_id, 'slug': job.stack.slug} if job.stack_id else None,
        'params': job.params,
        'result': job.result,
        'error': job.error,
        'exit_code': job.exit_code,
        'cancel_requested': job.cancel_requested,
        'created_by': actor_data(job.created_by),
        'created_at': iso(job.created_at),
        'claimed_at': iso(job.claimed_at),
        'finished_at': iso(job.finished_at),
        'log_count': job.log_seq,
    }


def stack_data(stack, *, now=None):
    from tenants.portfolio import stack_health
    last = stack.jobs.order_by('-created_at').first()
    return {
        'id': stack.pk,
        'tenant': tenant_ref(stack.tenant),
        'server': server_ref(stack.server),
        'slug': stack.slug,
        'status': stack.status,
        'compose_project': stack.compose_project,
        'stack_dir': stack.stack_dir,
        'api_domain': stack.api_domain,
        'panel_domain': stack.panel_domain,
        'api_url': stack.api_url,
        'panel_url': stack.panel_url,
        'sync_url': stack.sync_url,
        'branch_id': stack.branch_id,
        'has_branch_token': bool(stack.branch_token_sealed),
        'admin_email': stack.admin_email,
        'server_image': stack.server_image,
        'panel_image': stack.panel_image,
        'time_zone': stack.time_zone,
        'health': {
            'status': stack_health(stack, now=now or timezone.now()),
            'checked_at': iso(stack.health_checked_at),
            'response_ms': stack.response_ms,
            'version': stack.version_text,
            'detail': stack.health_detail,
        },
        'last_backup_at': iso(stack.last_backup_at),
        'last_backup': stack.last_backup or None,
        'backup_every_hours': stack.backup_every_hours,
        'notes': stack.notes,
        'last_job': job_short(last),
        'created_at': iso(stack.created_at),
        'updated_at': iso(stack.updated_at),
    }


# --- Enrollment and polling ---------------------------------------------------

def issue_enroll_token(server):
    raw = token(24)
    server.enroll_token_hash = digest(raw)
    server.enroll_expires_at = timezone.now() + timedelta(hours=ENROLL_HOURS)
    server.save(update_fields=['enroll_token_hash', 'enroll_expires_at', 'updated_at'])
    return raw


def install_command(control_url, raw):
    return f'curl -fsSL {control_url}/api/agent/install.sh | sudo bash -s -- {raw}'


def install_script(control_url):
    template = (Path(__file__).resolve().parent / 'agent' / 'install.sh').read_text('utf-8')
    return (template.replace('@@CONTROL_URL@@', control_url)
            .replace('@@AGENT_SHA256@@', agent_sha256()))


@transaction.atomic
def enroll(raw_token, facts):
    now = timezone.now()
    server = (Server.objects.select_for_update()
              .filter(enroll_token_hash=digest(raw_token or ''), enroll_expires_at__gt=now).first())
    if server is None or not raw_token:
        return None, None
    agent_token = token(32)
    server.agent_token_hash = digest(agent_token)
    server.agent_token_prefix = agent_token[:8]
    server.enroll_token_hash = ''
    server.enroll_expires_at = None
    server.enrolled_at = now
    server.last_seen_at = now
    server.facts = clean_facts(facts)
    server.agent_version = str(server.facts.get('agent') or '')[:40]
    server.save()
    return server, agent_token


def authenticate_agent(request):
    value = request.META.get('HTTP_AUTHORIZATION', '')
    scheme, _, raw = value.partition(' ')
    if scheme.lower() != 'bearer' or not raw.strip():
        return None
    return Server.objects.filter(agent_token_hash=digest(raw.strip())).first()


def clean_facts(facts):
    if not isinstance(facts, dict):
        return {}
    allowed = ('hostname', 'agent', 'python', 'kernel', 'os', 'load', 'cpus', 'mem_mb',
               'mem_free_mb', 'disk_free_gb', 'disk_total_gb', 'uptime_s', 'docker', 'compose')
    out = {}
    for key in allowed:
        value = facts.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = value
        elif isinstance(value, str):
            out[key] = value[:120]
        elif key == 'load' and isinstance(value, list):
            out[key] = [v for v in value[:3] if isinstance(v, (int, float))]
    return out


def job_payload(job):
    secrets_in = {}
    if job.secrets_sealed:
        import json
        secrets_in = json.loads(unseal(job.secrets_sealed, purpose=job.secrets_purpose))
    return {'id': job.pk, 'kind': job.kind, 'params': job.params, 'secrets': secrets_in,
            'settings': server_settings(job.server)}


@transaction.atomic
def poll(server, body):
    """Record the agent's facts; hand out the oldest queued job, if any."""
    now = timezone.now()
    facts = body.get('facts') if isinstance(body.get('facts'), dict) else None
    fields = {'last_seen_at': now}
    if facts:
        fields['facts'] = clean_facts(facts)
    version = str(body.get('agent_version') or '')[:40]
    if version:
        fields['agent_version'] = version
    Server.objects.filter(pk=server.pk).update(**fields)
    # A job still "running" while the agent asks for work means the agent
    # restarted mid-job: the outcome is unknown.
    for stale in AgentJob.objects.select_for_update().filter(server=server,
                                                              status=AgentJob.Status.RUNNING):
        finish_job(stale, {'status': 'failed', 'exit_code': None,
                           'error': 'The agent restarted while this job was running. '
                                    'Check the server, then run the job again.'})
    job = (AgentJob.objects.select_for_update(skip_locked=True, of=('self',))
           .select_related('server', 'stack')
           .filter(server=server, status=AgentJob.Status.QUEUED)
           .order_by('created_at').first())
    if job is None:
        return None
    job.status = AgentJob.Status.RUNNING
    job.claimed_at = now
    job.save(update_fields=['status', 'claimed_at'])
    if job.stack_id and job.kind == AgentJob.Kind.UPGRADE_STACK:
        CloudStack.objects.filter(pk=job.stack_id).update(status=CloudStack.Status.UPGRADING)
    return job_payload(job)


def append_logs(job, lines):
    rows = []
    for line in lines[:500]:
        if not isinstance(line, dict):
            continue
        seq = line.get('seq')
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
            continue
        stream = line.get('stream') if line.get('stream') in ('out', 'err', 'step') else 'out'
        ts = timezone.now()
        rows.append(AgentJobLog(job=job, seq=seq, ts=ts, stream=stream,
                                text=str(line.get('text') or '')[:2000]))
    AgentJobLog.objects.bulk_create(rows, ignore_conflicts=True)
    top = max((r.seq for r in rows), default=0)
    if top > job.log_seq:
        AgentJob.objects.filter(pk=job.pk, log_seq__lt=top).update(log_seq=top)
    return len(rows)


def _health_from(result):
    health = (result or {}).get('health') if isinstance(result, dict) else None
    return health if isinstance(health, dict) else None


def apply_health(stack, health, *, version=''):
    if not health:
        return
    status = health.get('status') if health.get('status') in ('ok', 'slow', 'down', 'unknown') else 'unknown'
    ms = health.get('response_ms')
    if status == 'ok' and isinstance(ms, int) and ms >= settings.FLEET_SLOW_MS:
        status = 'slow'
    stack.health_status = status
    stack.health_checked_at = timezone.now()
    stack.response_ms = ms if isinstance(ms, int) else None
    stack.version_text = str(health.get('version') or version or stack.version_text)[:120]
    stack.health_detail = str(health.get('detail') or '')[:500]


@transaction.atomic
def finish_job(job, body):
    from licenses.models import ControlEvent
    from vendor_api.common import audit

    job = (AgentJob.objects.select_for_update(of=('self',))
           .select_related('stack', 'server').get(pk=job.pk))
    if not job.is_open:
        return job
    status = body.get('status')
    if status not in (AgentJob.Status.SUCCEEDED, AgentJob.Status.FAILED, AgentJob.Status.CANCELLED):
        status = AgentJob.Status.FAILED
    result = body.get('result') if isinstance(body.get('result'), dict) else None
    job.status = status
    job.result = result
    job.error = str(body.get('error') or '')[:4000]
    code = body.get('exit_code')
    job.exit_code = code if isinstance(code, int) and not isinstance(code, bool) else None
    job.finished_at = timezone.now()
    job.secrets_sealed = ''  # job-scoped secrets never outlive the job
    job.save()

    stack = job.stack
    if stack is not None:
        ok = status == AgentJob.Status.SUCCEEDED
        if job.kind == AgentJob.Kind.PROVISION_STACK:
            stack.status = CloudStack.Status.READY if ok else CloudStack.Status.FAILED
        elif job.kind == AgentJob.Kind.UPGRADE_STACK:
            if ok and result and result.get('image'):
                stack.server_image = str(result['image'])[:200]
            stack.status = CloudStack.Status.READY
        elif job.kind == AgentJob.Kind.BACKUP_STACK and ok and result:
            backup = result.get('backup') if isinstance(result.get('backup'), dict) else {}
            stack.last_backup_at = timezone.now()
            stack.last_backup = {k: backup.get(k) for k in ('path', 'size', 'sha256', 'at')}
        if ok:
            apply_health(stack, _health_from(result),
                         version=(result or {}).get('version', '') if result else '')
            if job.kind == AgentJob.Kind.HEALTH and result and result.get('last_backup_at'):
                stack.last_backup_at = stack.last_backup_at or timezone.now()
        stack.save()
    audit(ControlEvent.Action.JOB_FINISH, tenant=stack.tenant if stack else None,
          job_id=job.pk, kind=job.kind, status=status, server_id=job.server_id,
          error=job.error[:300])
    return job


def queue_job(*, server, kind, params, stack=None, secrets_in=None, user=None):
    import json
    job = AgentJob(server=server, stack=stack, kind=kind, params=params,
                   created_by=user if getattr(user, 'is_authenticated', False) else None)
    if secrets_in:
        job.secrets_sealed = seal(json.dumps(secrets_in), purpose=job.secrets_purpose)
    job.save()
    return job


def stack_params(stack, **extra):
    params = {
        'slug': stack.slug,
        'compose_project': stack.compose_project,
        'stack_dir': stack.stack_dir,
        'api_domain': stack.api_domain,
        'panel_domain': stack.panel_domain,
        'server_image': stack.server_image,
        'panel_image': stack.panel_image,
        'admin_email': stack.admin_email,
        'branch_id': stack.branch_id,
        'time_zone': stack.time_zone,
        'org_name': stack.org_name or stack.tenant.org_name,
    }
    params.update(extra)
    return params


def new_stack(*, tenant, server, slug, server_image, admin_email, user, api_domain='',
              panel_domain='', panel_image='', time_zone='', org_name='', branch_id='',
              image_source='local', image_url='', image_sha256='', panel_locale='',
              panel_currency='', panel_loyalty='', adopt=False, stack_dir='', compose_project='',
              branch_token='', admin_password=''):
    """Validate, create the stack row and queue its provision job.

    ``adopt=True`` records a stack that already runs (set up by hand): no job
    is queued, the folder/project/branch token/admin login are the ones typed,
    and the stack is ready for health checks, backups and upgrades."""
    errors = {}
    host = server.host.lower()
    if not SLUG_RE.match(slug or ''):
        errors['slug'] = 'Use 2–40 lowercase letters, digits or dashes.'
    elif CloudStack.objects.filter(slug=slug).exists():
        errors['slug'] = 'A stack with this name already exists.'
    api_domain = (api_domain or f'{slug}-pos.{host}.nip.io').lower()
    panel_domain = (panel_domain if panel_domain is not None else '').lower()
    if panel_domain == '' and panel_image:
        panel_domain = f'{slug}-panel.{host}.nip.io'
    for field, value in (('api_domain', api_domain), ('panel_domain', panel_domain)):
        if value and not DOMAIN_RE.match(value):
            errors[field] = 'Enter a domain name like sultan-pos.1.2.3.4.nip.io.'
    if not IMAGE_RE.match(server_image or ''):
        errors['server_image'] = 'Enter a Docker image like alpha_pos_server:663a277.'
    if panel_image and not IMAGE_RE.match(panel_image):
        errors['panel_image'] = 'Enter a Docker image like alpha-pos-panel:16d736f.'
    time_zone = time_zone or tenant.time_zone or 'Asia/Tashkent'
    if not TZ_RE.match(time_zone):
        errors['time_zone'] = 'Enter an IANA time zone like Europe/Istanbul.'
    from django.core.validators import validate_email
    from django.core.exceptions import ValidationError
    try:
        validate_email(admin_email or '')
    except ValidationError:
        errors['admin_email'] = 'Enter the email the restaurant admin will log in with.'
    org_name = (org_name or tenant.org_name)[:200]
    if not ORG_RE.match(org_name):
        errors['org_name'] = 'The restaurant name has characters the server cannot take.'
    branch_id = branch_id or f'{slug}-main'
    if not BRANCH_RE.match(branch_id):
        errors['branch_id'] = 'Up to 64 letters, digits, dots, colons, dashes or underscores.'
    if image_source not in ('local', 'pull', 'url'):
        errors['image_source'] = 'Use local, pull or url.'
    if image_source == 'url' and (not image_url.startswith('https://')
                                  or not re.fullmatch(r'[0-9a-f]{64}', image_sha256 or '')):
        errors['image_url'] = 'A downloaded image needs an https:// address and its SHA-256.'
    root = server_settings(server)['stacks_root'].rstrip('/') or '/root'
    if adopt:
        if not PATH_RE.match(stack_dir or '') or not stack_dir.startswith(f'{root}/') \
                or '..' in stack_dir.split('/'):
            errors['stack_dir'] = f'Give the folder of the running stack (inside {root}).'
        if not PROJECT_RE.match(compose_project or ''):
            errors['compose_project'] = 'Give the compose project name (docker compose ls shows it).'
        if branch_token and not re.fullmatch(r'[A-Za-z0-9_-]{16,256}', branch_token):
            errors['branch_token'] = 'This does not look like a DESKTOP_BRANCH_TOKEN.'
    else:
        stack_dir = f'{root}/{slug}-pos'
        compose_project = f'{slug.replace("-", "_")}_cloud'
    if errors:
        raise ServerInputError(errors)
    if not adopt:
        branch_token = token(32)
        admin_password = token(18)
    stack = CloudStack(
        tenant=tenant, server=server, slug=slug, compose_project=compose_project,
        stack_dir=stack_dir, api_domain=api_domain, panel_domain=panel_domain,
        server_image=server_image, panel_image=panel_image, org_name=org_name,
        time_zone=time_zone, branch_id=branch_id, admin_email=admin_email.lower(),
        status=CloudStack.Status.READY if adopt else CloudStack.Status.PROVISIONING,
        created_by=user if getattr(user, 'is_authenticated', False) else None,
        notes='Adopted: set up by hand before the control center managed it.' if adopt else '',
    )
    stack.branch_token_sealed = seal(branch_token, purpose=stack.seal_purpose('branch_token'))
    stack.admin_password_sealed = seal(admin_password, purpose=stack.seal_purpose('admin_password'))
    stack.save()
    if adopt:
        return stack, None
    extra = {'image_source': image_source}
    if image_source == 'url':
        extra.update({'image_url': image_url, 'image_sha256': image_sha256})
    for key, value in (('panel_locale', panel_locale), ('panel_currency', panel_currency),
                       ('panel_loyalty', panel_loyalty)):
        if value:
            extra[key] = value
    job = queue_job(server=server, stack=stack, kind=AgentJob.Kind.PROVISION_STACK,
                    params=stack_params(stack, **extra),
                    secrets_in={'branch_token': branch_token, 'admin_password': admin_password},
                    user=user)
    return stack, job


def reveal(stack):
    return {
        'admin_email': stack.admin_email,
        'admin_password': unseal(stack.admin_password_sealed, purpose=stack.seal_purpose('admin_password')),
        'branch_token': unseal(stack.branch_token_sealed, purpose=stack.seal_purpose('branch_token')),
        'branch_id': stack.branch_id,
        'sync_url': stack.sync_url,
    }


# --- Health probe from the control center ---------------------------------------

def probe(stack, *, timeout=10):
    """GET https://<api_domain>/healthz and record the answer."""
    url = f'{stack.api_url}/healthz'
    started = time.monotonic()
    health = {'status': 'down'}
    try:
        request = urllib.request.Request(url, headers={'User-Agent': 'alpha-pos-control/2'})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(200).decode('utf-8', 'replace').strip()
            health = {'status': 'ok', 'version': body[:120],
                      'response_ms': int((time.monotonic() - started) * 1000)}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        health = {'status': 'down', 'detail': str(exc)[:300]}
    apply_health(stack, health)
    stack.save(update_fields=['health_status', 'health_checked_at', 'response_ms',
                              'version_text', 'health_detail', 'updated_at'])
    return health
