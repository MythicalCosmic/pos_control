from django.contrib import admin

from servers.models import AgentJob, CloudStack, Server


@admin.register(Server)
class ServerAdmin(admin.ModelAdmin):
    list_display = ('name', 'provider', 'host', 'last_seen_at', 'agent_version')
    exclude = ('agent_token_hash', 'enroll_token_hash')
    readonly_fields = ('agent_token_prefix', 'enrolled_at', 'last_seen_at', 'agent_version', 'facts',
                       'enroll_expires_at', 'created_by')


@admin.register(CloudStack)
class CloudStackAdmin(admin.ModelAdmin):
    list_display = ('slug', 'tenant', 'server', 'status', 'health_status', 'last_backup_at')
    list_filter = ('status', 'health_status', 'server')
    exclude = ('branch_token_sealed', 'admin_password_sealed')


@admin.register(AgentJob)
class AgentJobAdmin(admin.ModelAdmin):
    list_display = ('pk', 'kind', 'status', 'server', 'stack', 'created_at', 'finished_at')
    list_filter = ('kind', 'status', 'server')
    exclude = ('secrets_sealed',)
    readonly_fields = ('uid', 'server', 'stack', 'kind', 'params', 'result', 'error', 'exit_code',
                       'log_seq', 'created_by', 'created_at', 'claimed_at', 'finished_at')
