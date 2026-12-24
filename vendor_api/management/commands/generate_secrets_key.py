"""Print a fresh CONTROL_SECRETS_KEY (AES-256 key for secrets at rest).

    python manage.py generate_secrets_key

Put it in the server's .env. When replacing a key, move the old one to
CONTROL_SECRETS_OLD_KEYS so values sealed with it stay readable.
"""
from django.core.management.base import BaseCommand

from vendor_api.secretbox import new_key


class Command(BaseCommand):
    help = 'Print a new CONTROL_SECRETS_KEY value.'

    def handle(self, *args, **options):
        self.stdout.write(new_key())
