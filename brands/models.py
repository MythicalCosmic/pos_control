"""Brand packs (BRAND_PACK.md): everything that makes a till «theirs», as data.

A pack belongs to one restaurant and has numbered, immutable versions; one
version is published (what install codes and installers use by default). The
files of a pack are small (the contract caps a pack at 8 MiB), so they live in
the database with the rest of the pack: a database backup is a full backup.
"""
from django.conf import settings
from django.db import models


class BrandPack(models.Model):
    pack_id = models.SlugField(
        max_length=40, unique=True,
        help_text='brand.json "id": [a-z0-9-]{2,40}, stable per restaurant.',
    )
    name = models.CharField(max_length=40)
    tenant = models.OneToOneField(
        'tenants.Tenant', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='brand_pack',
    )
    published_version = models.ForeignKey(
        'brands.BrandPackVersion', on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return f'BrandPack<{self.pack_id}>'


class BrandPackVersion(models.Model):
    pack = models.ForeignKey(
        BrandPack, on_delete=models.CASCADE, related_name='versions',
    )
    version = models.PositiveIntegerField()
    # The normalized brand.json (defaults filled, id/version set).
    brand = models.JSONField(default=dict)
    # {"ok": bool, "errors": [...], "warnings": [...]} from brands.packer.
    validation = models.JSONField(default=dict, blank=True)
    # The exported .alphabrand (zip), built when the version is saved.
    archive = models.BinaryField(null=True, blank=True)
    archive_sha256 = models.CharField(max_length=64, blank=True, default='')
    archive_size = models.PositiveIntegerField(default=0)
    notes = models.CharField(max_length=500, blank=True, default='')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-version']
        constraints = [
            models.UniqueConstraint(
                fields=['pack', 'version'], name='brand_version_unique_per_pack',
            ),
        ]

    def __str__(self):
        return f'BrandPackVersion<{self.pack.pack_id} v{self.version}>'


class BrandAsset(models.Model):
    """One file of a pack version (mark.png, receipt.png, app.ico…)."""

    version = models.ForeignKey(
        BrandPackVersion, on_delete=models.CASCADE, related_name='assets',
    )
    name = models.CharField(max_length=32)
    content = models.BinaryField()
    sha256 = models.CharField(max_length=64)
    size = models.PositiveIntegerField()
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    # Made by the control center (receipt logo, icon) rather than uploaded.
    generated = models.BooleanField(default=False)

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(
                fields=['version', 'name'], name='brand_asset_unique_name',
            ),
        ]

    def __str__(self):
        return f'BrandAsset<{self.version} {self.name}>'
