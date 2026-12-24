from django.contrib import admin

from installs.models import InstallCode, InstallRedemption, RedeemAttempt


class RedemptionInline(admin.TabularInline):
    model = InstallRedemption
    fields = ('role', 'hostname', 'engine_version', 'till_version', 'ip', 'license_key', 'created_at')
    readonly_fields = fields
    extra = 0
    can_delete = False


@admin.register(InstallCode)
class InstallCodeAdmin(admin.ModelAdmin):
    list_display = ('code_hint', 'tenant', 'role', 'use_count', 'max_uses', 'expires_at', 'revoked_at')
    list_filter = ('role',)
    search_fields = ('tenant__org_name', 'code_hint', 'label')
    # Codes and tokens are sealed; showing a code again goes through the
    # audited vendor API.
    exclude = ('code_sealed', 'branch_token_sealed', 'code_hash')
    readonly_fields = ('tenant', 'role', 'code_hint', 'use_count', 'created_by', 'created_at',
                       'cloud_stack', 'sync_url', 'branch_id', 'region', 'brand_version', 'plan')
    inlines = [RedemptionInline]


@admin.register(RedeemAttempt)
class RedeemAttemptAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'ip', 'success', 'outcome', 'code_hint')
    list_filter = ('success', 'outcome')
    readonly_fields = ('ip', 'success', 'code_hint', 'outcome', 'created_at')
