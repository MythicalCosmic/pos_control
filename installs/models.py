"""Install codes: one short code sets up a till end to end (CONTROL_CENTER_V2.md §3).

The engine on a new PC calls ``POST /api/v1/install/redeem`` with the code; the
answer carries the licence key (registered for the restaurant without an
emailed invite), the cloud sync settings, the region and a one-time link to the
brand pack. Codes are stored as a SHA-256 (lookup) plus a sealed copy (so staff
can show a code again, audited); the branch token is sealed too.
"""
import hashlib
import secrets

from django.conf import settings
from django.db import models
from django.utils import timezone


# 32 symbols, no 0/O/1/I: readable over the phone and from paper.
ALPHABET = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ'
CODE_LENGTH = 12  # 60 bits


def generate_code():
    raw = ''.join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
    return f'{raw[:4]}-{raw[4:8]}-{raw[8:]}'


def normalize_code(text):
    """Upper-case, dashes/spaces dropped: what people type or scanners send."""
    return ''.join(ch for ch in str(text or '').upper() if ch.isalnum())


def code_digest(text):
    return hashlib.sha256(normalize_code(text).encode('ascii', 'ignore')).hexdigest()


class InstallCode(models.Model):
    class Role(models.TextChoices):
        MAIN = 'main', 'Main till'
        TERMINAL = 'terminal', 'Terminal'

    class State(models.TextChoices):
        ACTIVE = 'ACTIVE', 'Active'
        USED = 'USED', 'Used'
        EXPIRED = 'EXPIRED', 'Expired'
        REVOKED = 'REVOKED', 'Revoked'

    tenant = models.ForeignKey(
        'tenants.Tenant', on_delete=models.PROTECT, related_name='install_codes',
    )
    role = models.CharField(max_length=10, choices=Role.choices, default=Role.MAIN)
    code_hash = models.CharField(max_length=64, unique=True)
    code_sealed = models.TextField()
    code_hint = models.CharField(max_length=4)
    label = models.CharField(max_length=120, blank=True, default='')
    max_uses = models.PositiveIntegerField(default=1)
    use_count = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField()

    # What the code carries.
    plan = models.ForeignKey(
        'billing.SubscriptionPlan', on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )
    cloud_stack = models.ForeignKey(
        'servers.CloudStack', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='install_codes',
    )
    sync_url = models.CharField(max_length=300, blank=True, default='')
    branch_id = models.CharField(max_length=120, blank=True, default='')
    branch_token_sealed = models.TextField(blank=True, default='')
    region = models.JSONField(default=dict, blank=True)
    brand_version = models.ForeignKey(
        'brands.BrandPackVersion', on_delete=models.SET_NULL, null=True,
        blank=True, related_name='install_codes',
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'InstallCode<…{self.code_hint} {self.role} {self.tenant_id}>'

    def state(self, *, now=None):
        if self.revoked_at:
            return self.State.REVOKED
        if self.use_count >= self.max_uses:
            return self.State.USED
        if self.expires_at <= (now or timezone.now()):
            return self.State.EXPIRED
        return self.State.ACTIVE

    @property
    def code_purpose(self):
        return f'installs.code:{self.code_hash}'

    @property
    def branch_token_purpose(self):
        return f'installs.branch_token:{self.code_hash}'


class InstallRedemption(models.Model):
    code = models.ForeignKey(
        InstallCode, on_delete=models.CASCADE, related_name='redemptions',
    )
    license_key = models.ForeignKey(
        'licenses.LicenseKey', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='install_redemptions',
    )
    role = models.CharField(max_length=10)
    hostname = models.CharField(max_length=120, blank=True, default='')
    fingerprint = models.CharField(max_length=128, blank=True, default='')
    engine_version = models.CharField(max_length=40, blank=True, default='')
    till_version = models.CharField(max_length=40, blank=True, default='')
    ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class RedeemAttempt(models.Model):
    """Every redeem call, for the per-IP rate limit and support."""

    ip = models.GenericIPAddressField(null=True, blank=True, db_index=True)
    success = models.BooleanField(default=False)
    code_hint = models.CharField(max_length=4, blank=True, default='')
    outcome = models.CharField(max_length=32, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']


class BrandDownloadToken(models.Model):
    """The one-time brand pack link in a redeem answer."""

    token_hash = models.CharField(max_length=64, unique=True)
    version = models.ForeignKey(
        'brands.BrandPackVersion', on_delete=models.CASCADE, related_name='+',
    )
    redemption = models.ForeignKey(
        InstallRedemption, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='brand_tokens',
    )
    expires_at = models.DateTimeField()
    max_downloads = models.PositiveIntegerField(default=3)
    download_count = models.PositiveIntegerField(default=0)
    last_download_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
