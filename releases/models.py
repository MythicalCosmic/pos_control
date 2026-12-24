"""Releases (till and engine versions), update channels, and the files the
control center hands out (branded installers and other downloads).

Large files live on disk under ``CONTROL_FILES_ROOT`` (a persistent volume);
rows keep their relative path, size and SHA-256.
"""
from django.conf import settings
from django.db import models


class Release(models.Model):
    class Product(models.TextChoices):
        TILL = 'till', 'Till app'
        ENGINE = 'engine', 'Till server (engine)'

    class Source(models.TextChoices):
        UPLOAD = 'upload', 'Uploaded'
        SERVER_FILE = 'server_file', 'File on the control server'
        UPDATE_REPO = 'update_repo', 'Update repository'
        MANIFEST = 'manifest', 'Downloads manifest'

    product = models.CharField(max_length=10, choices=Product.choices)
    version = models.CharField(max_length=40)
    notes = models.TextField(blank=True, default='')
    source = models.CharField(
        max_length=16, choices=Source.choices, default=Source.UPLOAD,
    )
    # The universal setup (till) or the engine installer, when on this server.
    filename = models.CharField(max_length=255, blank=True, default='')
    path = models.CharField(max_length=500, blank=True, default='')
    size = models.BigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True, default='')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['product', '-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['product', 'version'], name='release_unique_version',
            ),
        ]

    def __str__(self):
        return f'Release<{self.product} {self.version}>'

    @property
    def has_file(self):
        return bool(self.path)


class Channel(models.Model):
    """A named update channel ("stable", "sultan"): the version its tills see.
    The till reads ``/api/v1/updates/<product>/<name>/manifest.json``."""

    product = models.CharField(max_length=10, choices=Release.Product.choices)
    name = models.SlugField(max_length=40)
    description = models.CharField(max_length=255, blank=True, default='')
    release = models.ForeignKey(
        Release, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='channels',
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['product', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['product', 'name'], name='channel_unique_name',
            ),
        ]

    def __str__(self):
        return f'Channel<{self.product}/{self.name}>'


class ReleaseSource(models.Model):
    """Last snapshot of an outside source of versions."""

    class Kind(models.TextChoices):
        UPDATE_REPO = 'update_repo', 'Update repository metadata'
        DOWNLOADS_MANIFEST = 'downloads_manifest', 'Downloads portal manifest'

    kind = models.CharField(max_length=24, choices=Kind.choices, unique=True)
    data = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)


class Download(models.Model):
    """A file for a restaurant (or for everyone when tenant is empty)."""

    class Kind(models.TextChoices):
        BRANDED_INSTALLER = 'branded_installer', 'Branded installer'
        BRAND_PACK = 'brand_pack', 'Brand pack'
        TILL_SETUP = 'till_setup', 'Till setup'
        ENGINE_SETUP = 'engine_setup', 'Till server setup'
        OTHER = 'other', 'Other'

    tenant = models.ForeignKey(
        'tenants.Tenant', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='downloads',
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    label = models.CharField(max_length=200)
    filename = models.CharField(max_length=255)
    path = models.CharField(max_length=500)
    size = models.BigIntegerField(default=0)
    sha256 = models.CharField(max_length=64)
    release = models.ForeignKey(
        Release, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    engine_release = models.ForeignKey(
        Release, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    brand_version = models.ForeignKey(
        'brands.BrandPackVersion', on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )
    install_code = models.ForeignKey(
        'installs.InstallCode', on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Download<{self.filename}>'
