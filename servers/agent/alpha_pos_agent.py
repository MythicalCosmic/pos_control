#!/usr/bin/env python3
"""Alpha POS server agent: one small service on each server the control
center manages.

It polls the control center over HTTPS with its own token and runs ONLY the
jobs written below (provision_stack, upgrade_stack, backup_stack, health,
restart_stack). Every parameter is validated here again, commands are run as
argument lists (never through a shell), and no SSH key or password ever leaves
the control center. Python 3.8+ standard library only.

    alpha_pos_agent.py enroll --control-url https://control… --token <one-time token>
    alpha_pos_agent.py run          # what the systemd service runs
    alpha_pos_agent.py facts        # print what the agent reports
"""
import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

AGENT_VERSION = '1.0.0'
CONFIG_PATH = os.environ.get('ALPHA_POS_AGENT_CONFIG', '/etc/alpha-pos-agent/config.json')
DEFAULT_POLL_SECONDS = 10

SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,38}[a-z0-9]$')
PROJECT_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{1,59}$')
DOMAIN_RE = re.compile(r'^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$')
IMAGE_RE = re.compile(r'^[a-z0-9][a-z0-9._/-]{0,200}(:[A-Za-z0-9._-]{1,128})?(@sha256:[0-9a-f]{64})?$')
EMAIL_RE = re.compile(r'^[^@\s"\'\\]{1,64}@[A-Za-z0-9.-]{1,190}$')
TZ_RE = re.compile(r'^[A-Za-z_]{1,32}(/[A-Za-z0-9_+-]{1,32}){0,2}$')
PATH_RE = re.compile(r'^/[A-Za-z0-9._/-]{1,250}$')
BRANCH_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$')  # = the engine's rule
TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{16,256}$')
CONTAINER_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
ORG_RE = re.compile(r'^[^\x00-\x1f\'"`$\\]{1,200}$')
LANG_RE = re.compile(r'^[a-z]{2}$')
CURRENCY_RE = re.compile(r'^[A-Z]{3}$')
SHA_RE = re.compile(r'^[0-9a-f]{64}$')

DB_NAME = 'alpha_pos'
DB_USER = 'alpha_pos'
CADDY_BEGIN = '# BEGIN alpha-pos {slug}'
CADDY_END = '# END alpha-pos {slug}'


class JobError(Exception):
    """A job step failed; the message goes to the control center."""


class Cancelled(Exception):
    pass


# --- Parameter checks (the control center checks them too) -----------------

def need(params, key, pattern, label=None):
    value = params.get(key)
    if not isinstance(value, str) or not pattern.match(value):
        raise JobError(f'Invalid {label or key}: {value!r}')
    return value


def optional(params, key, pattern, default=''):
    value = params.get(key, default)
    if value in (None, ''):
        return default
    if not isinstance(value, str) or not pattern.match(value):
        raise JobError(f'Invalid {key}: {value!r}')
    return value


def stack_dir_for(params, settings):
    stack_dir = need(params, 'stack_dir', PATH_RE, 'stack directory')
    root = settings.get('stacks_root') or '/root'
    real = os.path.realpath(stack_dir)
    if '..' in stack_dir.split('/') or not (real + '/').startswith(os.path.realpath(root) + '/'):
        raise JobError(f'The stack directory must be inside {root}.')
    if real in ('/', os.path.realpath(root)):
        raise JobError('Refusing to use the stacks root itself as a stack directory.')
    return real


# --- Files the stack is made of ------------------------------------------------

def compose_text(slug, project):
    """The stack: db, redis, media_init, web — web on the shared edge network
    with the alias <slug>-web (the Sultan Tandir recipe of 2026-12-23)."""
    return f'''# Written by the Alpha POS agent. Image and secrets live in .env.
name: {project}
services:
  db:
    image: postgres:17-alpine
    restart: unless-stopped
    environment:
      POSTGRES_DB: {DB_NAME}
      POSTGRES_USER: {DB_USER}
      POSTGRES_PASSWORD: ${{DB_PASSWORD:?DB_PASSWORD must be set in .env}}
    volumes:
      - postgres_data:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U {DB_USER}"]
      interval: 5s
      timeout: 5s
      retries: 10
  redis:
    image: redis:7-alpine
    restart: unless-stopped
    volumes:
      - redis_data:/data
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 5s
      timeout: 5s
      retries: 10
  media_init:
    image: ${{ALPHA_POS_IMAGE:?ALPHA_POS_IMAGE must be set in .env}}
    user: "0:0"
    entrypoint: ["/bin/sh", "-c"]
    command:
      - mkdir -p /app/private_media && chown app:app /app/private_media && chmod 0750 /app/private_media
    restart: "no"
    volumes:
      - media_data:/app/private_media
  web:
    image: ${{ALPHA_POS_IMAGE:?ALPHA_POS_IMAGE must be set in .env}}
    restart: unless-stopped
    env_file:
      - .env
    environment:
      DB_ENGINE: django.db.backends.postgresql
      DB_NAME: {DB_NAME}
      DB_USER: {DB_USER}
      DB_HOST: db
      DB_PORT: "5432"
      MEDIA_ROOT: /app/private_media
    volumes:
      - media_data:/app/private_media
    depends_on:
      media_init:
        condition: service_completed_successfully
      db:
        condition: service_healthy
      redis:
        condition: service_healthy
    networks:
      default: {{}}
      edge:
        aliases: [{slug}-web]
volumes:
  postgres_data:
  redis_data:
  media_data:
networks:
  edge:
    external: true
'''


def fernet_key():
    return base64.urlsafe_b64encode(os.urandom(32)).decode('ascii')


def env_text(params, secrets_in, *, secret_key=None, db_password=None, fernet=None):
    """.env of a new stack. SECRET_KEY, the DB password and the licence Fernet
    key are made here and never leave this server."""
    slug = params['slug']
    api = params['api_domain']
    panel = params.get('panel_domain') or ''
    branch_id = params['branch_id']
    token = secrets_in['branch_token']
    hosts = ','.join(x for x in (api, f'{slug}-web', 'localhost', '127.0.0.1') if x)
    origins = ','.join(f'https://{d}' for d in (api, panel) if d)
    lines = [
        '# Written by the Alpha POS agent for the control center. Keep this file private.',
        'DEBUG=False',
        f'SECRET_KEY={secret_key or secrets.token_urlsafe(64)}',
        f'ALLOWED_HOSTS={hosts}',
        f'CSRF_TRUSTED_ORIGINS={origins}',
        'CORS_ALLOW_ALL=True',
        f'DB_PASSWORD={db_password or secrets.token_urlsafe(32)}',
        'WEB_CONCURRENCY=2',
        'REDIS_URL=redis://redis:6379/0',
        'USE_REDIS=True',
        'DEPLOYMENT_MODE=cloud',
        'BRANCH_ID=cloud',
        f'CLOUD_DEFAULT_TARGET_BRANCH_ID={branch_id}',
        f'LICENSE_FERNET_KEY={fernet or fernet_key()}',
        'LICENSE_CONTROL_CENTER_URL=',
        'LICENSE_HEARTBEAT_DISABLED=1',
        f'ALPHA_POS_ADMIN_EMAIL={params["admin_email"]}',
        f'ALPHA_POS_ADMIN_PASSWORD={secrets_in["admin_password"]}',
        f'DESKTOP_BRANCH_TOKEN={token}',
        'BRANCH_TOKEN_MAP=' + json.dumps({token: branch_id}, separators=(',', ':')),
        'TRUST_FORWARDED_PROTO=True',
        f'TZ={params.get("time_zone") or "Asia/Tashkent"}',
        f'ALPHA_POS_IMAGE={params["server_image"]}',
    ]
    return '\n'.join(lines) + '\n'


def read_env(path):
    values = {}
    with open(path, encoding='utf-8') as handle:
        for line in handle:
            if '=' in line and not line.lstrip().startswith('#'):
                key, value = line.rstrip('\n').split('=', 1)
                values[key.strip()] = value
    return values


def set_env_value(path, key, value):
    with open(path, encoding='utf-8') as handle:
        lines = handle.read().splitlines()
    out, found = [], False
    for line in lines:
        if line.startswith(f'{key}='):
            out.append(f'{key}={value}')
            found = True
        else:
            out.append(line)
    if not found:
        out.append(f'{key}={value}')
    write_private(path, '\n'.join(out) + '\n')


def write_private(path, text):
    tmp = f'{path}.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def caddy_block(slug, api_domain, panel_domain, panel_port=80):
    lines = [CADDY_BEGIN.format(slug=slug), f'{api_domain} {{', '\tencode zstd gzip',
             f'\treverse_proxy {slug}-web:8000', '}']
    if panel_domain:
        lines += [f'{panel_domain} {{', '\tencode zstd gzip',
                  f'\treverse_proxy {slug}-admin-panel:{int(panel_port)}', '}']
    lines.append(CADDY_END.format(slug=slug))
    return '\n'.join(lines) + '\n'


def caddy_with_block(current, slug, block):
    """The Caddyfile with this stack's managed block replaced (or appended);
    everything else is kept byte for byte."""
    begin, end = CADDY_BEGIN.format(slug=slug), CADDY_END.format(slug=slug)
    out, skipping = [], False
    for line in current.splitlines():
        if line.strip() == begin:
            skipping = True
            continue
        if line.strip() == end:
            skipping = False
            continue
        if not skipping:
            out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return '\n'.join(out) + ('\n\n' if out else '') + block


# --- Talking to the control center ------------------------------------------

class Control:
    def __init__(self, url, token=None):
        self.url = url.rstrip('/')
        self.token = token
        self.context = ssl.create_default_context()

    def post(self, path, body, *, timeout=30):
        data = json.dumps(body).encode('utf-8')
        request = urllib.request.Request(f'{self.url}{path}', data=data, method='POST')
        request.add_header('Content-Type', 'application/json')
        request.add_header('User-Agent', f'alpha-pos-agent/{AGENT_VERSION}')
        if self.token:
            request.add_header('Authorization', f'Bearer {self.token}')
        context = self.context if self.url.startswith('https://') else None
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            return json.loads(response.read().decode('utf-8') or '{}')


def load_config():
    with open(CONFIG_PATH, encoding='utf-8') as handle:
        return json.load(handle)


def facts():
    info = {'hostname': socket.gethostname(), 'agent': AGENT_VERSION,
            'python': platform.python_version(), 'kernel': platform.release()}
    try:
        with open('/etc/os-release', encoding='utf-8') as handle:
            for line in handle:
                if line.startswith('PRETTY_NAME='):
                    info['os'] = line.split('=', 1)[1].strip().strip('"')
    except OSError:
        pass
    try:
        info['load'] = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        pass
    info['cpus'] = os.cpu_count()
    try:
        with open('/proc/meminfo', encoding='utf-8') as handle:
            for line in handle:
                if line.startswith('MemTotal:'):
                    info['mem_mb'] = int(line.split()[1]) // 1024
                elif line.startswith('MemAvailable:'):
                    info['mem_free_mb'] = int(line.split()[1]) // 1024
    except OSError:
        pass
    try:
        usage = shutil.disk_usage('/')
        info['disk_free_gb'] = round(usage.free / 1e9, 1)
        info['disk_total_gb'] = round(usage.total / 1e9, 1)
    except OSError:
        pass
    try:
        with open('/proc/uptime', encoding='utf-8') as handle:
            info['uptime_s'] = int(float(handle.read().split()[0]))
    except OSError:
        pass
    docker = shutil.which('docker')
    if docker:
        try:
            out = subprocess.run([docker, 'version', '--format', '{{.Server.Version}}'],
                                 capture_output=True, text=True, timeout=10)
            info['docker'] = out.stdout.strip() or None
            out = subprocess.run([docker, 'compose', 'version', '--short'],
                                 capture_output=True, text=True, timeout=10)
            info['compose'] = out.stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            info['docker'] = None
    return info


# --- Running a job --------------------------------------------------------------

class Job:
    """Streams log lines to the control center in small batches."""

    def __init__(self, control, job):
        self.control = control
        self.id = job['id']
        self.kind = job['kind']
        self.params = job.get('params') or {}
        self.secrets = job.get('secrets') or {}
        self.settings = job.get('settings') or {}
        self.seq = 0
        self.buffer = []
        self.lock = threading.Lock()
        self.cancel = False
        self.last_flush = time.monotonic()

    def log(self, text, stream='out'):
        for line in str(text).splitlines() or ['']:
            with self.lock:
                self.seq += 1
                self.buffer.append({'seq': self.seq, 'ts': now_iso(), 'stream': stream,
                                    'text': redact(line, self.secrets)[:2000]})
        if len(self.buffer) >= 40 or time.monotonic() - self.last_flush > 1.0:
            self.flush()

    def step(self, title):
        self.check_cancel()
        self.log(title, 'step')

    def flush(self):
        with self.lock:
            batch, self.buffer = self.buffer, []
        self.last_flush = time.monotonic()
        if not batch:
            return
        for attempt in range(5):
            try:
                answer = self.control.post(f'/api/agent/jobs/{self.id}/log', {'lines': batch})
                self.cancel = bool(answer.get('cancel'))
                return
            except (urllib.error.URLError, OSError, ValueError):
                time.sleep(min(2 ** attempt, 10))
        with self.lock:
            self.buffer = batch + self.buffer  # keep for the next flush

    def check_cancel(self):
        if self.cancel:
            raise Cancelled()

    def run(self, argv, *, cwd=None, timeout=900, stdin_file=None, stdout_file=None, check=True,
            quiet=False):
        """Run a command (argument list, no shell) streaming its output. A
        watchdog kills it at ``timeout`` even when it prints nothing."""
        self.check_cancel()
        if not quiet:
            self.log('$ ' + ' '.join(argv), 'out')
        stdout = open(stdout_file, 'wb') if stdout_file else subprocess.PIPE
        stdin = open(stdin_file, 'rb') if stdin_file else subprocess.DEVNULL
        timed_out = threading.Event()
        try:
            process = subprocess.Popen(argv, cwd=cwd, stdin=stdin, stdout=stdout,
                                       stderr=subprocess.PIPE if stdout_file else subprocess.STDOUT)

            def kill():
                timed_out.set()
                process.kill()

            watchdog = threading.Timer(timeout, kill)
            watchdog.start()
            lines = []
            stream = process.stderr if stdout_file else process.stdout
            try:
                for raw in iter(stream.readline, b''):
                    line = raw.decode('utf-8', 'replace').rstrip()
                    lines.append(line)
                    if not quiet:
                        self.log(line, 'err' if stdout_file else 'out')
                code = process.wait()
            finally:
                watchdog.cancel()
        finally:
            if stdout_file:
                stdout.close()
            if stdin_file:
                stdin.close()
        if timed_out.is_set():
            raise JobError(f'{os.path.basename(argv[0])} {" ".join(argv[1:3])} took longer than {timeout} s.')
        if check and code != 0:
            raise JobError(f'Command failed (exit {code}): {" ".join(argv[:4])}…')
        return code, '\n'.join(lines[-200:])


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def redact(text, values):
    for value in values.values():
        if isinstance(value, str) and len(value) >= 8:
            text = text.replace(value, '••••')
    return text


def docker():
    path = shutil.which('docker')
    if not path:
        raise JobError('Docker is not installed on this server.')
    return path


def compose(job, stack_dir, project, *args, **kwargs):
    return job.run([docker(), 'compose', '-p', project, '--project-directory', stack_dir,
                    '-f', os.path.join(stack_dir, 'docker-compose.yaml'), *args], cwd=stack_dir,
                   **kwargs)


def wait_web(job, stack_dir, project, *, seconds=240):
    job.log('Waiting for the server to answer /healthz (migrations run first)…')
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        code, out = compose(job, stack_dir, project, 'exec', '-T', 'web', 'curl', '-fsS',
                            'http://127.0.0.1:8000/healthz', check=False, quiet=True, timeout=30)
        if code == 0:
            job.log(f'Server answers: {out.strip()[:120]}')
            return out.strip()
        time.sleep(4)
    raise JobError('The server did not answer /healthz in time.')


def public_check(job, domain, *, attempts=20):
    url = f'https://{domain}/healthz'
    for attempt in range(attempts):
        started = time.monotonic()
        try:
            with urllib.request.urlopen(url, timeout=10, context=ssl.create_default_context()) as response:
                body = response.read(200).decode('utf-8', 'replace').strip()
                ms = int((time.monotonic() - started) * 1000)
                job.log(f'{url} answers in {ms} ms: {body[:80]}')
                return {'status': 'ok', 'response_ms': ms, 'version': body[:120]}
        except (urllib.error.URLError, OSError, ssl.SSLError) as exc:
            if attempt == attempts - 1:
                job.log(f'{url} does not answer yet ({exc}); the certificate may still be coming.', 'err')
                return {'status': 'down', 'detail': str(exc)[:300]}
            time.sleep(6)
    return {'status': 'unknown'}


def ensure_image(job, image, source, url='', sha256=''):
    if source == 'pull':
        job.run([docker(), 'pull', image], timeout=1800)
    elif source == 'url':
        if not url.startswith('https://') or not SHA_RE.match(sha256 or ''):
            raise JobError('Loading an image needs an https:// URL and its SHA-256.')
        with tempfile.NamedTemporaryFile(suffix='.tar', delete=False) as tmp:
            path = tmp.name
        try:
            job.log(f'Downloading the image from {url}…')
            digest = hashlib.sha256()
            with urllib.request.urlopen(url, timeout=60, context=ssl.create_default_context()) as response, \
                    open(path, 'wb') as out:
                while chunk := response.read(1 << 20):
                    out.write(chunk)
                    digest.update(chunk)
            if digest.hexdigest() != sha256:
                raise JobError('The downloaded image does not match its SHA-256.')
            job.run([docker(), 'load', '-i', path], timeout=1800)
        finally:
            os.unlink(path)
    code, _ = job.run([docker(), 'image', 'inspect', '--format', '{{.Id}}', image], check=False,
                      quiet=True, timeout=60)
    if code != 0:
        raise JobError(f'The image {image} is not on this server (load it once, or use pull).')
    job.log(f'Image {image} is present.')


def install_caddy_block(job, settings, slug, api_domain, panel_domain, panel_port=80):
    caddy_file = settings.get('caddy_file') or ''
    container = settings.get('caddy_container') or ''
    if not caddy_file or not container:
        job.log('No Caddy settings for this server: add the site by hand '
                f'({api_domain} → {slug}-web:8000).', 'err')
        return False
    if not PATH_RE.match(caddy_file) or not CONTAINER_RE.match(container):
        raise JobError('Invalid Caddy settings on the server record.')
    with open(caddy_file, encoding='utf-8') as handle:
        current = handle.read()
    candidate = caddy_with_block(current, slug,
                                 caddy_block(slug, api_domain, panel_domain, panel_port))
    with tempfile.NamedTemporaryFile('w', delete=False, suffix='.Caddyfile') as tmp:
        tmp.write(candidate)
        candidate_path = tmp.name
    try:
        job.run([docker(), 'exec', '-i', '-w', '/etc/caddy', container, 'caddy', 'validate',
                 '--config', '-', '--adapter', 'caddyfile'], stdin_file=candidate_path, timeout=120)
    finally:
        os.unlink(candidate_path)
    backup = f'{caddy_file}.before-{slug}-{int(time.time())}'
    shutil.copy2(caddy_file, backup)
    job.log(f'Caddyfile backed up to {backup}.')
    with open(caddy_file, 'w', encoding='utf-8') as handle:
        handle.write(candidate)
    job.run([docker(), 'exec', container, 'caddy', 'reload', '--config', '/etc/caddy/Caddyfile'],
            timeout=120)
    return True


def start_panel(job, params, settings):
    image = optional(params, 'panel_image', IMAGE_RE)
    if not image:
        job.log('No admin panel image chosen: skipping the panel.')
        return False
    slug = params['slug']
    name = f'{slug}-admin-panel'
    network = settings.get('edge_network') or 'edge'
    job.run([docker(), 'rm', '-f', name], check=False, quiet=True, timeout=60)
    argv = [docker(), 'run', '-d', '--name', name, '--restart', 'unless-stopped',
            '--network', network, '-e', f'API_UPSTREAM={slug}-web:8000']
    for key, env in (('panel_locale', 'PANEL_DEFAULT_LOCALE'), ('panel_currency', 'PANEL_CURRENCY'),
                     ('time_zone', 'PANEL_TIME_ZONE'), ('panel_loyalty', 'PANEL_LOYALTY')):
        value = params.get(key)
        if isinstance(value, str) and re.match(r'^[A-Za-z0-9_/+-]{1,40}$', value):
            argv += ['-e', f'{env}={value}']
    job.run(argv + [image], timeout=300)
    return True


def backup(job, stack_dir, project, *, label='backup', retain=14):
    folder = os.path.join(stack_dir, 'backups')
    os.makedirs(folder, mode=0o700, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d-%H%M%S')
    path = os.path.join(folder, f'{label}-{stamp}.dump')
    compose(job, stack_dir, project, 'exec', '-T', 'db', 'pg_dump', '-U', DB_USER, '-Fc', DB_NAME,
            stdout_file=path, timeout=3600)
    os.chmod(path, 0o600)
    size = os.path.getsize(path)
    if size < 1024:
        raise JobError('The backup is suspiciously small; check the database.')
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    job.log(f'Backup {path}: {size / 1e6:.1f} MB.')
    dumps = sorted(f for f in os.listdir(folder) if f.endswith('.dump') and f.startswith('backup-'))
    for old in dumps[:-retain] if retain > 0 else []:
        os.unlink(os.path.join(folder, old))
        job.log(f'Removed old backup {old}.')
    return {'path': path, 'size': size, 'sha256': digest.hexdigest(), 'at': now_iso()}


def manage(job, stack_dir, project, *args, timeout=600):
    return compose(job, stack_dir, project, 'exec', '-T', 'web', 'python', 'manage.py', *args,
                   timeout=timeout)


# --- The whitelisted jobs ----------------------------------------------------

def job_provision_stack(job):
    p, settings = job.params, job.settings
    slug = need(p, 'slug', SLUG_RE)
    project = need(p, 'compose_project', PROJECT_RE)
    api = need(p, 'api_domain', DOMAIN_RE, 'API domain')
    panel = optional(p, 'panel_domain', DOMAIN_RE)
    image = need(p, 'server_image', IMAGE_RE, 'server image')
    need(p, 'admin_email', EMAIL_RE, 'admin email')
    need(p, 'branch_id', BRANCH_RE, 'branch id')
    optional(p, 'time_zone', TZ_RE)
    org = need(p, 'org_name', ORG_RE, 'restaurant name')
    for key in ('branch_token', 'admin_password'):
        if not TOKEN_RE.match(str(job.secrets.get(key) or '')):
            raise JobError(f'The job is missing its {key}.')
    stack_dir = stack_dir_for(p, settings)

    job.step('1. Stack folder')
    env_path = os.path.join(stack_dir, '.env')
    if os.path.exists(env_path) and not p.get('resume'):
        raise JobError(f'{stack_dir} already holds a stack. Pick another name or resume.')
    os.makedirs(stack_dir, mode=0o700, exist_ok=True)
    with open(os.path.join(stack_dir, 'docker-compose.yaml'), 'w', encoding='utf-8') as handle:
        handle.write(compose_text(slug, project))
    if not os.path.exists(env_path):
        write_private(env_path, env_text(p, job.secrets))
        job.log('Wrote docker-compose.yaml and .env (fresh SECRET_KEY, database password, licence key).')
    else:
        set_env_value(env_path, 'ALPHA_POS_IMAGE', image)
        job.log('Resuming: kept the existing .env.')

    job.step('2. Image')
    ensure_image(job, image, p.get('image_source') or 'local', p.get('image_url') or '',
                 p.get('image_sha256') or '')
    network = settings.get('edge_network') or 'edge'
    if not CONTAINER_RE.match(network):
        raise JobError('Invalid edge network name on the server record.')
    code, _ = job.run([docker(), 'network', 'inspect', network], check=False, quiet=True, timeout=30)
    if code != 0:
        job.run([docker(), 'network', 'create', network], timeout=60)

    job.step('3. Database and cache')
    compose(job, stack_dir, project, 'up', '-d', 'db', 'redis', timeout=600)

    job.step('4. Server (migrations run on start)')
    compose(job, stack_dir, project, 'up', '-d', 'media_init', 'web', timeout=900)
    version = wait_web(job, stack_dir, project)

    job.step('5. Licence (offline, perpetual) and admin login')
    manage(job, stack_dir, project, 'activate_offline', '--email', 'vendor@local', '--org', org,
           '--perpetual')
    manage(job, stack_dir, project, 'bootstrap_admin')

    job.step('6. Admin panel')
    panel_started = start_panel(job, p, settings) if panel else False

    job.step('7. HTTPS site (Caddy)')
    port = p.get('panel_port', 80)
    port = port if isinstance(port, int) and 0 < port < 65536 else 80
    caddy = install_caddy_block(job, settings, slug, api, panel if panel_started else '', port)

    job.step('8. Health check')
    health = public_check(job, api) if caddy else {'status': 'unknown'}
    return {'version': version, 'health': health, 'panel': panel_started, 'caddy': caddy,
            'stack_dir': stack_dir}


def job_upgrade_stack(job):
    p = job.params
    project = need(p, 'compose_project', PROJECT_RE)
    image = need(p, 'server_image', IMAGE_RE, 'server image')
    stack_dir = stack_dir_for(p, job.settings)
    env_path = os.path.join(stack_dir, '.env')
    previous = read_env(env_path).get('ALPHA_POS_IMAGE', '')
    if not previous:
        raise JobError('The stack .env has no ALPHA_POS_IMAGE: upgrade it by hand once.')
    job.step('1. Backup before the upgrade')
    snapshot = backup(job, stack_dir, project, label='pre-upgrade', retain=0)
    job.step(f'2. Image {image}')
    ensure_image(job, image, p.get('image_source') or 'local', p.get('image_url') or '',
                 p.get('image_sha256') or '')
    job.step('3. Start the new version (migrations run on start)')
    set_env_value(env_path, 'ALPHA_POS_IMAGE', image)
    try:
        compose(job, stack_dir, project, 'up', '-d', 'media_init', 'web', timeout=900)
        version = wait_web(job, stack_dir, project)
    except (JobError, Cancelled) as exc:
        job.step('Upgrade failed: rolling back to the previous version')
        job.log(str(exc), 'err')
        set_env_value(env_path, 'ALPHA_POS_IMAGE', previous)
        compose(job, stack_dir, project, 'stop', 'web', check=False, timeout=300)
        compose(job, stack_dir, project, 'exec', '-T', 'db', 'pg_restore', '--clean', '--if-exists',
                '-U', DB_USER, '-d', DB_NAME, stdin_file=snapshot['path'], check=False, timeout=3600)
        compose(job, stack_dir, project, 'up', '-d', 'media_init', 'web', timeout=900)
        version = wait_web(job, stack_dir, project)
        raise JobError(f'The upgrade to {image} failed and was rolled back to {previous} '
                       f'(database restored from {snapshot["path"]}). Server says: {version}')
    job.step('4. Health check')
    health = public_check(job, need(p, 'api_domain', DOMAIN_RE, 'API domain'), attempts=5)
    return {'version': version, 'previous_image': previous, 'image': image, 'backup': snapshot,
            'health': health}


def job_backup_stack(job):
    p = job.params
    project = need(p, 'compose_project', PROJECT_RE)
    stack_dir = stack_dir_for(p, job.settings)
    job.step('Back up the database')
    retain = p.get('retain', 14)
    retain = retain if isinstance(retain, int) and 0 < retain <= 365 else 14
    return {'backup': backup(job, stack_dir, project, retain=retain)}


def job_health(job):
    p = job.params
    project = need(p, 'compose_project', PROJECT_RE)
    stack_dir = stack_dir_for(p, job.settings)
    job.step('Containers')
    _, out = compose(job, stack_dir, project, 'ps', '--format', 'json', check=False, timeout=60)
    containers = []
    for line in out.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        items = item if isinstance(item, list) else [item]
        for entry in items:
            containers.append({'service': entry.get('Service'), 'state': entry.get('State'),
                               'health': entry.get('Health'), 'status': entry.get('Status')})
    job.step('Server')
    code, version = compose(job, stack_dir, project, 'exec', '-T', 'web', 'curl', '-fsS',
                            'http://127.0.0.1:8000/healthz', check=False, timeout=30)
    usage = shutil.disk_usage(stack_dir)
    folder = os.path.join(stack_dir, 'backups')
    last_backup = None
    if os.path.isdir(folder):
        dumps = sorted((os.path.getmtime(os.path.join(folder, f)), f) for f in os.listdir(folder)
                       if f.endswith('.dump'))
        if dumps:
            last_backup = dt.datetime.fromtimestamp(dumps[-1][0], dt.timezone.utc).isoformat()
    health = public_check(job, need(p, 'api_domain', DOMAIN_RE, 'API domain'), attempts=2)
    return {'containers': containers, 'internal_ok': code == 0, 'version': version.strip()[:120],
            'disk_free_gb': round(usage.free / 1e9, 1), 'last_backup_at': last_backup,
            'health': health}


def job_restart_stack(job):
    p = job.params
    project = need(p, 'compose_project', PROJECT_RE)
    stack_dir = stack_dir_for(p, job.settings)
    job.step('Restart the server')
    compose(job, stack_dir, project, 'restart', 'web', timeout=600)
    version = wait_web(job, stack_dir, project)
    health = public_check(job, need(p, 'api_domain', DOMAIN_RE, 'API domain'), attempts=5)
    return {'version': version, 'health': health}


JOBS = {
    'provision_stack': job_provision_stack,
    'upgrade_stack': job_upgrade_stack,
    'backup_stack': job_backup_stack,
    'health': job_health,
    'restart_stack': job_restart_stack,
}


def run_job(control, payload):
    job = Job(control, payload)
    handler = JOBS.get(job.kind)
    status, result, message, code = 'failed', None, '', 1
    try:
        if handler is None:
            raise JobError(f'This agent does not run "{job.kind}" jobs.')
        job.log(f'Alpha POS agent {AGENT_VERSION} on {socket.gethostname()}: {job.kind}')
        result = handler(job)
        status, code = 'succeeded', 0
        job.log('Done.', 'step')
    except Cancelled:
        status, message = 'cancelled', 'Cancelled by the control center.'
        job.log(message, 'err')
    except JobError as exc:
        message = str(exc)
        job.log(message, 'err')
    except Exception as exc:  # noqa: BLE001 - report anything, never die
        message = f'Unexpected error: {exc.__class__.__name__}: {exc}'
        job.log(message, 'err')
    job.flush()
    finish = {'status': status, 'exit_code': code, 'result': result, 'error': message}
    for attempt in range(10):
        try:
            control.post(f'/api/agent/jobs/{job.id}/finish', finish)
            return status
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(min(2 ** attempt, 30))
    return status


# --- Commands -----------------------------------------------------------------

def cmd_enroll(args):
    control = Control(args.control_url)
    answer = control.post('/api/agent/enroll', {'enroll_token': args.token, 'facts': facts()})
    data = answer.get('data') or {}
    if not answer.get('success') or not data.get('agent_token'):
        print(f'Enrollment refused: {answer.get("message") or answer}', file=sys.stderr)
        return 1
    os.makedirs(os.path.dirname(CONFIG_PATH), mode=0o700, exist_ok=True)
    write_private(CONFIG_PATH, json.dumps({
        'control_url': args.control_url.rstrip('/'), 'token': data['agent_token'],
        'server_id': data.get('server_id'), 'poll_seconds': data.get('poll_seconds', DEFAULT_POLL_SECONDS),
    }, indent=2))
    print(f'Enrolled as server {data.get("server_id")} ({data.get("server_name", "")}).')
    return 0


def cmd_run(_args):
    config = load_config()
    control = Control(config['control_url'], config['token'])
    pause = int(config.get('poll_seconds') or DEFAULT_POLL_SECONDS)
    failures = 0
    last_facts = 0
    info = {}
    while True:
        try:
            if time.monotonic() - last_facts > 300:
                info, last_facts = facts(), time.monotonic()
            answer = control.post('/api/agent/poll', {'facts': info, 'agent_version': AGENT_VERSION})
            failures = 0
            data = answer.get('data') or {}
            job = data.get('job')
            if job:
                run_job(control, job)
                continue
            time.sleep(int(data.get('poll_after_s') or pause))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                print('The control center refused this agent token; re-enroll the server.',
                      file=sys.stderr)
                time.sleep(300)
            else:
                failures += 1
                time.sleep(min(60, pause * 2 ** min(failures, 4)))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            failures += 1
            print(f'poll failed: {exc}', file=sys.stderr)
            time.sleep(min(60, pause * 2 ** min(failures, 4)))


def cmd_facts(_args):
    print(json.dumps(facts(), indent=2))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description='Alpha POS server agent')
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('enroll')
    p.add_argument('--control-url', required=True)
    p.add_argument('--token', required=True)
    p.set_defaults(func=cmd_enroll)
    sub.add_parser('run').set_defaults(func=cmd_run)
    sub.add_parser('facts').set_defaults(func=cmd_facts)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
