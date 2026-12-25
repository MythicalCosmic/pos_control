"""Fill a LOCAL database with a realistic Alpha POS fleet for trying the
control center (and for screenshots). Refuses to run with DEBUG=False.

    DEBUG=True python manage.py seed_demo [--password demo-pass-123]

Creates the plan catalog (Basic 150 000, Pro 350 000, Enterprise 750 000
so'm / 30 days), the restaurants as they are numbered live (4 Smart Food,
5 Şehir Cafe, 6 a Şehir duplicate, 8 Sultan Tandir), tills with heartbeats,
the Smart Food VPS with Sultan Tandir's cloud stack and a few jobs, a
published brand pack, install codes, releases and channels, and a vendor
login "owner".
"""
import io
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone
from PIL import Image, ImageDraw

from billing.models import Payment, Subscription, SubscriptionPlan
from billing.services.billing import bind_plan_to_subscription
from brands import packer
from brands.models import BrandPack
from brands.services import publish, save_version
from installs.services import create_code
from licenses.models import ControlEvent, HeartbeatEvent, LicenseKey
from releases.models import Channel, Release
from servers.models import AgentJob, AgentJobLog, CloudStack, Server
from tenants.models import Tenant, TenantContact, TenantNote
from vendor_api.secretbox import seal, token


def demo_logo(text, fg, bg, size=1024):
    image = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((40, 40, size - 40, size - 40), fill=bg)
    draw.ellipse((110, 110, size - 110, size - 110), outline=fg, width=18)
    draw.text((size // 2, size // 2), text, fill=fg, anchor='mm', font_size=300)
    buf = io.BytesIO()
    image.save(buf, format='PNG')
    return buf.getvalue()


class Command(BaseCommand):
    help = 'Seed a local database with a realistic demo fleet (DEBUG only).'

    def add_arguments(self, parser):
        parser.add_argument('--password', default='demo-pass-123')

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError('seed_demo only runs with DEBUG=True (never on a live server).')
        if Tenant.objects.exists():
            raise CommandError('The database already has restaurants; use an empty one.')
        with transaction.atomic():
            self.seed(options['password'])
            self.reset_sequences()
        self.stdout.write(self.style.SUCCESS('Demo fleet ready. Vendor login: owner / '
                                             f'{options["password"]}'))

    def stand_in_release(self, product, number, filename, notes, owner, kib):
        from pathlib import Path

        from brands.packer import sha256_file
        from vendor_api.common import resolve_path
        relative = Path('releases') / product / number / filename
        path = resolve_path(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'MZ' + b'\0' * 62 + b'Alpha POS demo stand-in, not an installer. ' * (kib * 24))
        return Release.objects.create(product=product, version=number, notes=notes,
                                      source=Release.Source.UPLOAD, filename=filename,
                                      path=str(relative), size=path.stat().st_size,
                                      sha256=sha256_file(path), created_by=owner)

    def reset_sequences(self):
        """The restaurants keep their live ids (4, 5, 6, 8); on PostgreSQL that
        leaves the id sequence behind, so the next new restaurant would collide."""
        from django.core.management.color import no_style
        from releases.models import Download
        statements = connection.ops.sequence_reset_sql(
            no_style(), [Tenant, Release, Channel, Download, Server, CloudStack, AgentJob])
        with connection.cursor() as cursor:
            for sql in statements:
                cursor.execute(sql)

    def beat(self, key, minutes, version='1.0.50', till='', orders=None, ip='84.54.76.120'):
        payload = {'client_version': version, 'branch_id': 'main', 'metrics': {}}
        if till:
            payload['till_version'] = till
        if key.label:
            payload['hostname'] = key.label
        if orders is not None:
            payload['metrics']['orders_24h'] = orders
        event = HeartbeatEvent.objects.create(license_key=key, client_version=version,
                                              branch_id='main', ip=ip, payload=payload,
                                              fingerprint=f'fp-{key.pk}')
        HeartbeatEvent.objects.filter(pk=event.pk).update(
            received_at=timezone.now() - timedelta(minutes=minutes))

    def seed(self, password):
        now = timezone.now()
        owner, _ = User.objects.get_or_create(username='owner', defaults={
            'email': 'owner@alpha.local', 'first_name': 'Mythical', 'last_name': 'Cosmic'})
        owner.is_staff = owner.is_superuser = True
        owner.set_password(password)
        owner.save()
        plans = {}
        for code, name, price, order, text in (
                ('basic', 'Basic', '150000', 10, 'Single till. Core POS + cloud sync.'),
                ('pro', 'Pro', '350000', 20, 'Multi-till, analytics, and the Telegram delivery bot.'),
                ('enterprise', 'Enterprise', '750000', 30,
                 'Unlimited tills, priority support, custom integrations.')):
            plans[code] = SubscriptionPlan.objects.create(
                code=code, name=name, price=Decimal(price), description=text, period_days=30,
                warn_days=3, grace_days=3, sort_order=order)

        def restaurant(pk, name, email, slug, city, country, tz, plan, balance, paid_days):
            tenant = Tenant.objects.create(pk=pk, org_name=name, email=email, slug=slug, city=city,
                                           country=country, time_zone=tz, balance=Decimal(balance))
            sub = Subscription(tenant=tenant)
            bind_plan_to_subscription(sub, plans[plan])
            sub.paid_through = now + timedelta(days=paid_days)
            sub.last_charged_at = sub.paid_through - timedelta(days=30)
            sub.save()
            return tenant

        smart = restaurant(4, 'Smart Food', 'smartfood@alpha.local', 'smart-food', 'Marhamat', 'UZ',
                           'Asia/Tashkent', 'enterprise', '6350000', 20)
        shehir = restaurant(5, 'Şehir Cafe', 'shehir@alpha.local', 'shehir', 'Marhamat', 'UZ',
                            'Asia/Tashkent', 'pro', '0', 5)
        duplicate = restaurant(6, 'Şehir Cafe (duplicate)', 'shehir2@alpha.local', 'shehir-old',
                               'Marhamat', 'UZ', 'Asia/Tashkent', 'pro', '0', -9)
        sultan = restaurant(8, 'Sultan Tandir', 'sultantandir@alpha.local', 'sultan-tandir',
                            'Istanbul', 'TR', 'Europe/Istanbul', 'enterprise', '0', 358)
        Payment.objects.create(tenant=sultan, amount=Decimal('9000000'), kind=Payment.Kind.TOPUP,
                               source=Payment.Source.MANUAL, balance_after=Decimal('9000000'),
                               actor=owner, note='Prepaid year (cash)')
        Payment.objects.create(tenant=smart, amount=Decimal('750000'), kind=Payment.Kind.CHARGE,
                               source=Payment.Source.SYSTEM, balance_after=Decimal('6350000'),
                               note='subscription charge (30d)')

        keys = {}
        keys['sf-main'], _ = LicenseKey.issue(smart, notes='Main till')
        keys['sf-old'], _ = LicenseKey.issue(smart, notes='Old till (retired 2026-09)')
        keys['sh-main'], _ = LicenseKey.issue(shehir, notes='Kassa')
        keys['dup'], _ = LicenseKey.issue(duplicate, notes='Test install')
        keys['sultan'], _ = LicenseKey.issue(sultan, notes='Install code …9TPA · KASSA-1')
        for name, label, role in (('sf-main', 'KASSA-1', 'main'), ('sf-old', 'KASSA-OLD', 'main'),
                                  ('sh-main', 'SEHIR-KASSA', 'main'), ('sultan', 'KASSA-1', 'main')):
            keys[name].label, keys[name].role = label, role
            keys[name].save(update_fields=['label', 'role'])
        keys['sf-old'].status = LicenseKey.Status.REVOKED
        keys['sf-old'].save()
        keys['sh-main'].message = 'Your subscription renews in 5 days. Please top up.'
        keys['sh-main'].save(update_fields=['message'])
        self.beat(keys['sf-main'], 2, '1.0.50', '1.0.23', orders=214, ip='213.230.75.48')
        self.beat(keys['sh-main'], 60 * 31, '1.0.50', '1.0.25', orders=0, ip='95.46.96.33')
        self.beat(keys['dup'], 60 * 24 * 60, '1.0.47', '', ip='95.46.96.34')
        self.beat(keys['sultan'], 4, '1.0.50', '1.0.26', orders=63, ip='88.230.1.20')

        TenantContact.objects.create(tenant=sultan, name='Mehmet Yılmaz', role='owner',
                                     phone='+90 532 000 00 00', is_primary=True)
        TenantContact.objects.create(tenant=sultan, name='Sultan Müdür', role='manager',
                                     email='mudur@sultantandir.local')
        TenantContact.objects.create(tenant=smart, name='Smart Food owner', role='owner',
                                     phone='+998 90 205 50 80', telegram='@smartfood', is_primary=True)
        TenantNote.objects.create(tenant=sultan, author=owner, pinned=True,
                                  body='Wholesale (B2B price lists) asked for; offered a "Toptan" '
                                       'category until it exists.')
        TenantNote.objects.create(tenant=shehir, author=owner,
                                  body='Till offline since yesterday evening — call the manager.')

        server = Server.objects.create(
            name='Smart Food VPS', provider=Server.Provider.CONTABO, host='169.58.114.63',
            created_by=owner, config={'caddy_file': '/root/alpha_pos_server/caddy/Caddyfile',
                                      'caddy_container': 'caddy-caddy-1', 'stacks_root': '/root',
                                      'edge_network': 'edge'},
            agent_token_hash='0' * 64, agent_token_prefix='demo0000', enrolled_at=now - timedelta(days=2),
            last_seen_at=now - timedelta(seconds=20), agent_version='1.0.0',
            facts={'hostname': 'vmi2847193', 'os': 'Ubuntu 24.04.1 LTS', 'docker': '27.3.1',
                   'compose': '2.29.7', 'cpus': 8, 'mem_mb': 24000, 'mem_free_mb': 9800,
                   'disk_free_gb': 118.4, 'disk_total_gb': 400.0, 'load': [0.42, 0.37, 0.31],
                   'uptime_s': 5_400_000, 'agent': '1.0.0'})
        Server.objects.create(name='Control VPS (vStack)', provider=Server.Provider.VSTACK,
                              host='78.111.91.113', created_by=owner,
                              notes='The control center itself. Outages: Dec 11–15, Dec 19–23.')
        stack = CloudStack(
            tenant=sultan, server=server, slug='sultan', compose_project='sultan_tandir_cloud',
            stack_dir='/root/sultan-tandir-pos', api_domain='sultan-pos.169.58.114.63.nip.io',
            panel_domain='sultan-panel.169.58.114.63.nip.io',
            server_image='alpha_pos_server:sultan-tz-6c112ba', panel_image='alpha-pos-panel:16d736f',
            org_name='Sultan Tandir', time_zone='Europe/Istanbul', branch_id='sultan-tandir-main',
            admin_email='admin@sultantandir.local', status=CloudStack.Status.READY,
            health_status='ok', health_checked_at=now - timedelta(minutes=3), response_ms=212,
            version_text='ok 6c112ba-sultan', last_backup_at=now - timedelta(hours=7),
            last_backup={'path': '/root/sultan-tandir-pos/backups/backup-20261225-030000.dump',
                         'size': 18_400_000}, created_by=owner)
        stack.branch_token_sealed = seal(token(32), purpose=stack.seal_purpose('branch_token'))
        stack.admin_password_sealed = seal(token(18), purpose=stack.seal_purpose('admin_password'))
        stack.save()
        job = AgentJob.objects.create(server=server, stack=stack, kind=AgentJob.Kind.PROVISION_STACK,
                                      status=AgentJob.Status.SUCCEEDED, created_by=owner,
                                      params={'slug': 'sultan'}, claimed_at=now - timedelta(days=2),
                                      finished_at=now - timedelta(days=2) + timedelta(minutes=4),
                                      exit_code=0, result={'version': 'ok 6c112ba-sultan'})
        lines = [('step', '1. Stack folder'), ('out', 'Wrote docker-compose.yaml and .env (fresh '
                 'SECRET_KEY, database password, licence key).'), ('step', '2. Image'),
                 ('out', 'Image alpha_pos_server:sultan-tz-6c112ba is present.'),
                 ('step', '3. Database and cache'), ('out', ' Container sultan_tandir_cloud-db-1  Started'),
                 ('step', '4. Server (migrations run on start)'),
                 ('out', 'Server answers: ok 6c112ba-sultan'),
                 ('step', '5. Licence (offline, perpetual) and admin login'),
                 ('out', 'Activated offline licence for Sultan Tandir (perpetual).'),
                 ('step', '6. Admin panel'), ('step', '7. HTTPS site (Caddy)'),
                 ('out', 'Caddyfile backed up to /root/alpha_pos_server/caddy/Caddyfile.before-sultan.'),
                 ('step', '8. Health check'),
                 ('out', 'https://sultan-pos.169.58.114.63.nip.io/healthz answers in 212 ms'),
                 ('step', 'Done.')]
        for seq, (stream, text) in enumerate(lines, start=1):
            AgentJobLog.objects.create(job=job, seq=seq, stream=stream, text=text,
                                       ts=job.claimed_at + timedelta(seconds=seq * 12))
        job.log_seq = len(lines)
        job.save(update_fields=['log_seq'])
        AgentJob.objects.filter(pk=job.pk).update(created_at=job.claimed_at - timedelta(seconds=4))
        backup = AgentJob.objects.create(server=server, stack=stack, kind=AgentJob.Kind.BACKUP_STACK,
                                         status=AgentJob.Status.SUCCEEDED, params={'slug': 'sultan'},
                                         claimed_at=now - timedelta(hours=7),
                                         finished_at=now - timedelta(hours=7) + timedelta(seconds=40),
                                         exit_code=0)
        AgentJobLog.objects.create(job=backup, seq=1, stream='step', text='Back up the database',
                                   ts=backup.claimed_at)
        backup.log_seq = 1
        backup.save(update_fields=['log_seq'])
        AgentJob.objects.filter(pk=backup.pk).update(created_at=backup.claimed_at - timedelta(seconds=2))

        pack = BrandPack.objects.create(pack_id='sultan-tandir', name='Sultan Tandir', tenant=sultan,
                                        created_by=owner)
        brand = packer.default_brand('sultan-tandir', 'Sultan Tandir', 'TR')
        brand['colors'] = {'primary': '#6B3F1D', 'on_primary': '#FFFFFF', 'accent': '#D9A441',
                           'paper': '#FBF6EE'}
        brand['installer'] = {'product_name': 'Sultan Tandir POS', 'shortcut_name': 'Sultan Tandir POS'}
        version = save_version(pack, brand, uploads={'mark.png': demo_logo('ST', '#D9A441', '#2A1A10')},
                               user=owner, notes='From their logo')
        publish(pack, version)
        smart_pack = BrandPack.objects.create(pack_id='smart-food', name='Smart Food', tenant=smart,
                                              created_by=owner)
        sf_brand = packer.default_brand('smart-food', 'Smart Food', 'UZ')
        sf_brand['colors'] = {'primary': '#1BA36D', 'on_primary': '#FFFFFF', 'accent': '#E0A100',
                              'paper': '#F3F4F1'}
        sf_brand['features']['smart_coin'] = True
        save_version(smart_pack, sf_brand, uploads={'mark.png': demo_logo('α', '#1BA36D', '#0B1A30')},
                     user=owner)
        main_code, _ = create_code(tenant=sultan, role='main', user=owner, plan=plans['enterprise'],
                                   cloud={'stack': stack}, brand_version=version, label='Front till')
        create_code(tenant=sultan, role='terminal', user=owner, max_uses=3, brand_version=version,
                    label='Waiter terminals')

        for product, number, notes in (('till', '1.0.23', 'Smart Food edition'),
                                       ('till', '1.0.25', 'Şehir edition'),
                                       ('till', '1.0.26', 'Sultan Tandir: Turkish, lira, UTC+3'),
                                       ('engine', '1.0.50', 'Backup/restore, data rescue')):
            Release.objects.create(product=product, version=number, notes=notes,
                                   source=Release.Source.MANIFEST, created_by=owner)
        Channel.objects.create(product='till', name='stable', description='Every restaurant')
        sultan_channel = Channel.objects.create(product='till', name='sultan',
                                                description='Sultan Tandir only')
        sultan.update_channel = 'sultan'
        sultan.save(update_fields=['update_channel'])

        # Stand-in setup files (small fake programs, NOT real installers) so the
        # demo can promote a channel and build a branded installer end to end.
        till = self.stand_in_release('till', '1.0.27', 'AlphaPOS-Setup-1.0.27.exe',
                                     'One universal till: brand packs, install codes (demo file)',
                                     owner, 180)
        engine = self.stand_in_release('engine', '1.0.51', 'AlphaPOS-Server-Setup.exe',
                                       'The headless engine for the one-app till (demo file)',
                                       owner, 90)
        sultan_channel.release = till
        sultan_channel.updated_by = owner
        sultan_channel.save()
        from releases.services import build_branded_installer
        build_branded_installer(version, release_id=till.pk, engine_release_id=engine.pk,
                                install_code_id=main_code.pk, role='main', user=owner)
        for action, tenant, meta in (
                (ControlEvent.Action.INSTALL_CODE_CREATE, sultan, {'role': 'main'}),
                (ControlEvent.Action.STACK_CREATE, sultan, {'slug': 'sultan'}),
                (ControlEvent.Action.BRAND_PUBLISH, sultan, {'pack_id': 'sultan-tandir', 'version': 1}),
                (ControlEvent.Action.SET_MESSAGE, shehir, {'new': keys['sh-main'].message})):
            ControlEvent.objects.create(actor=owner, action=action, tenant=tenant, metadata=meta)
