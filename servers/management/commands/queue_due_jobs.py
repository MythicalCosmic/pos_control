"""Queue the routine jobs that are due: a database backup for every ready
stack whose last backup is older than its backup_every_hours (0 = off).

    15 * * * *  docker compose exec -T web python manage.py queue_due_jobs
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from servers.models import AgentJob, CloudStack
from servers.services import queue_job, stack_params


class Command(BaseCommand):
    help = 'Queue due backups for cloud stacks.'

    def handle(self, *args, **options):
        now = timezone.now()
        queued = 0
        for stack in CloudStack.objects.filter(status=CloudStack.Status.READY,
                                               backup_every_hours__gt=0).select_related('server', 'tenant'):
            due = stack.last_backup_at is None or (
                now - stack.last_backup_at >= timedelta(hours=stack.backup_every_hours))
            busy = AgentJob.objects.filter(stack=stack, status__in=('queued', 'running')).exists()
            if due and not busy:
                queue_job(server=stack.server, stack=stack, kind=AgentJob.Kind.BACKUP_STACK,
                          params=stack_params(stack))
                queued += 1
        self.stdout.write(f'Queued {queued} backup job(s).')
