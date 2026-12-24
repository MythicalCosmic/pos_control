from django.contrib import admin

from brands.models import BrandAsset, BrandPack, BrandPackVersion


class BrandAssetInline(admin.TabularInline):
    model = BrandAsset
    fields = ('name', 'size', 'width', 'height', 'generated', 'sha256')
    readonly_fields = fields
    extra = 0
    can_delete = False


@admin.register(BrandPack)
class BrandPackAdmin(admin.ModelAdmin):
    list_display = ('pack_id', 'name', 'tenant', 'published_version', 'updated_at')
    search_fields = ('pack_id', 'name', 'tenant__org_name')
    readonly_fields = ('created_at', 'updated_at', 'created_by')


@admin.register(BrandPackVersion)
class BrandPackVersionAdmin(admin.ModelAdmin):
    list_display = ('pack', 'version', 'archive_size', 'created_by', 'created_at')
    list_filter = ('pack',)
    readonly_fields = ('pack', 'version', 'brand', 'validation', 'archive_sha256', 'archive_size',
                       'created_by', 'created_at')
    exclude = ('archive',)
    inlines = [BrandAssetInline]

    def has_change_permission(self, request, obj=None):
        return False  # versions are immutable: save a new one in Brand Studio
