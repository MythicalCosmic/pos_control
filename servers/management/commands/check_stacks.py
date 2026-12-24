"""Probe every cloud stack's public /healthz and record ok / slow / down.

Run it every few minutes from cron (the fleet board and the CLOUD_DOWN chip
read what it records):

    */5 * * * *  docker compose exec -T web python manage.py check_stacks
"""
from django.core.management.base import BaseCommand

from servers.models import CloudStack
from servers.services import probe


class Command(BaseCommand):
    help = 'Check the health of every ready cloud stack.'

    def handle(self, *args, **options):
        stacks = CloudStack.objects.filter(
            status__in=(CloudStack.Status.READY, CloudStack.Status.UPGRADING),
        ).select_related('server')
        for stack in stacks:
            health = probe(stack)
            self.stdout.write(f'{stack.slug:<20} {health["status"]:<6} '
                              f'{health.get("response_ms", "-")} ms {health.get("version", "")}')
