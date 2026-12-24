from django.contrib import admin

from releases.models import Channel, Download, Release


@admin.register(Release)
class ReleaseAdmin(admin.ModelAdmin):
    list_display = ('product', 'version', 'source', 'size', 'created_at')
    list_filter = ('product', 'source')
    readonly_fields = ('path', 'size', 'sha256', 'created_by', 'created_at')


@admin.register(Channel)
class ChannelAdmin(admin.ModelAdmin):
    list_display = ('product', 'name', 'release', 'updated_at')


@admin.register(Download)
class DownloadAdmin(admin.ModelAdmin):
    list_display = ('filename', 'tenant', 'kind', 'size', 'created_at')
    list_filter = ('kind',)
    readonly_fields = ('path', 'size', 'sha256', 'created_by', 'created_at')
