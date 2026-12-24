"""Servers, cloud stacks and the jobs their agent runs.

No SSH key or password is kept here. A server runs a small agent (one systemd
service, servers/agent/alpha_pos_agent.py) that polls the control center over
HTTPS with its own token and runs only whitelisted jobs; secrets a job needs
travel inside that job, sealed at rest (vendor_api.secretbox) and wiped once
the job finishes.
"""
import uuid

from django.conf import settings
from django.db import models


class Server(models.Model):
    class Provider(models.TextChoices):
        CONTABO = 'contabo', 'Contabo'
        AWS = 'aws', 'AWS'
        SERVERSPACE = 'serverspace', 'ServerSpace'
        HETZNER = 'hetzner', 'Hetzner'
        VSTACK = 'vstack', 'vStack'
        DIGITALOCEAN = 'digitalocean', 'DigitalOcean'
        OTHER = 'other', 'Other'

    name = models.CharField(max_length=120)
    provider = models.CharField(
        max_length=20, choices=Provider.choices, default=Provider.OTHER,
    )
    host = models.CharField(
        max_length=255, help_text='Public IP or host name (used for nip.io domains).',
    )
    notes = models.TextField(blank=True, default='')
    # caddy_file, caddy_container, stacks_root, edge_network (served to the
    # UI as "settings").
    config = models.JSONField(default=dict, blank=True)

    # Agent credentials: only hashes. The enrollment token (shown once in the
    # install command) is exchanged for the agent token at first contact.
    agent_token_hash = models.CharField(
        max_length=64, unique=True, null=True, blank=True,
    )
    agent_token_prefix = models.CharField(max_length=8, blank=True, default='')
    enroll_token_hash = models.CharField(
        max_length=64, blank=True, default='', db_index=True,
    )
    enroll_expires_at = models.DateTimeField(null=True, blank=True)
    enrolled_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True, db_index=True)
    agent_version = models.CharField(max_length=40, blank=True, default='')
    facts = models.JSONField(default=dict, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return f'Server<{self.name} {self.host}>'


class CloudStack(models.Model):
    """One restaurant's cloud server stack (db, redis, media_init, web) on a
    server, with its API and admin-panel domains."""

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        PROVISIONING = 'provisioning', 'Provisioning'
        READY = 'ready', 'Ready'
        FAILED = 'failed', 'Failed'
        UPGRADING = 'upgrading', 'Upgrading'
        STOPPED = 'stopped', 'Stopped'

    tenant = models.ForeignKey(
        'tenants.Tenant', on_delete=models.PROTECT, related_name='cloud_stacks',
    )
    server = models.ForeignKey(
        Server, on_delete=models.PROTECT, related_name='stacks',
    )
    slug = models.SlugField(max_length=40, unique=True)
    compose_project = models.CharField(max_length=60)
    stack_dir = models.CharField(max_length=255)
    api_domain = models.CharField(max_length=255)
    panel_domain = models.CharField(max_length=255, blank=True, default='')
    server_image = models.CharField(max_length=200)
    panel_image = models.CharField(max_length=200, blank=True, default='')
    org_name = models.CharField(max_length=200, blank=True, default='')
    time_zone = models.CharField(max_length=64, default='Asia/Tashkent')
    branch_id = models.CharField(max_length=120)
    branch_token_sealed = models.TextField(blank=True, default='')
    admin_email = models.EmailField()
    admin_password_sealed = models.TextField(blank=True, default='')

    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.DRAFT, db_index=True,
    )
    # Last health probe: status ok|slow|down|unknown, response time, the
    # /healthz text (carries the server version), detail.
    health_status = models.CharField(max_length=12, default='unknown')
    health_checked_at = models.DateTimeField(null=True, blank=True)
    response_ms = models.PositiveIntegerField(null=True, blank=True)
    version_text = models.CharField(max_length=120, blank=True, default='')
    health_detail = models.CharField(max_length=500, blank=True, default='')

    last_backup_at = models.DateTimeField(null=True, blank=True)
    last_backup = models.JSONField(default=dict, blank=True)
    backup_every_hours = models.PositiveIntegerField(default=24)
    notes = models.TextField(blank=True, default='')

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['slug']

    def __str__(self):
        return f'CloudStack<{self.slug} on {self.server.name}>'

    @property
    def api_url(self):
        return f'https://{self.api_domain}'

    @property
    def panel_url(self):
        return f'https://{self.panel_domain}' if self.panel_domain else ''

    @property
    def sync_url(self):
        return f'{self.api_url}/api/sync'

    def seal_purpose(self, field):
        return f'servers.stack:{self.slug}:{field}'


class AgentJob(models.Model):
    class Kind(models.TextChoices):
        PROVISION_STACK = 'provision_stack', 'Provision a cloud stack'
        UPGRADE_STACK = 'upgrade_stack', 'Upgrade a cloud stack'
        BACKUP_STACK = 'backup_stack', 'Back up a cloud stack'
        HEALTH = 'health', 'Health check'
        RESTART_STACK = 'restart_stack', 'Restart a cloud stack'

    class Status(models.TextChoices):
        QUEUED = 'queued', 'Queued'
        RUNNING = 'running', 'Running'
        SUCCEEDED = 'succeeded', 'Succeeded'
        FAILED = 'failed', 'Failed'
        CANCELLED = 'cancelled', 'Cancelled'

    uid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    server = models.ForeignKey(Server, on_delete=models.CASCADE, related_name='jobs')
    stack = models.ForeignKey(
        CloudStack, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='jobs',
    )
    kind = models.CharField(max_length=24, choices=Kind.choices)
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True,
    )
    params = models.JSONField(default=dict, blank=True)
    # Job-scoped secrets (e.g. the new stack's branch token), sealed; wiped
    # when the job finishes.
    secrets_sealed = models.TextField(blank=True, default='')
    result = models.JSONField(null=True, blank=True)
    error = models.TextField(blank=True, default='')
    exit_code = models.IntegerField(null=True, blank=True)
    cancel_requested = models.BooleanField(default=False)
    log_seq = models.PositiveIntegerField(default=0)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['server', 'status'])]

    def __str__(self):
        return f'AgentJob<{self.pk} {self.kind} {self.status}>'

    @property
    def secrets_purpose(self):
        return f'servers.job:{self.uid}'

    @property
    def is_open(self):
        return self.status in (self.Status.QUEUED, self.Status.RUNNING)


class AgentJobLog(models.Model):
    job = models.ForeignKey(AgentJob, on_delete=models.CASCADE, related_name='logs')
    seq = models.PositiveIntegerField()
    ts = models.DateTimeField()
    # out | err | step (a step header the UI highlights)
    stream = models.CharField(max_length=8, default='out')
    text = models.TextField()

    class Meta:
        ordering = ['seq']
        constraints = [
            models.UniqueConstraint(fields=['job', 'seq'], name='agent_log_unique_seq'),
        ]
