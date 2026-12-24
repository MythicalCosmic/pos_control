"""Tenants: one row per restaurant / chain that's been issued an
invite, regardless of whether they've redeemed it.

InviteCode is the gating mechanism — registration is not self-serve;
the vendor (you) issues a one-time code, the customer enters it in the
alpha_pos setup wizard along with their email + org name, and the
control center exchanges the code for a license key.
"""
import secrets

from django.db import models


class Tenant(models.Model):
    """A restaurant (or a chain, eventually) the vendor has signed up.

    Email is the natural key but display uses org_name. `notes` is a
    free-text scratchpad for the support staff — kept off the heartbeat
    response so customers never see it.
    """
    org_name = models.CharField(max_length=200)
    email = models.EmailField(unique=True)
    notes = models.TextField(blank=True, default='')

    # Prepaid wallet. The subscription charges its price from here once per
    # period (see billing.services). When it can't cover the next period the
    # heartbeat reports EXPIRED and the POS kill switch fires. Topped up only
    # through a payment provider (Click / Payme).
    # Never write this directly outside billing.services — go through
    # credit_balance()/settle() so the Payment ledger stays consistent.
    balance = models.DecimalField(
        max_digits=14, decimal_places=2, default=0,
        help_text='Prepaid balance. Charged per subscription period.',
    )

    # External payment-provider customer reference (Click / Payme / Stripe).
    billing_external_id = models.CharField(
        max_length=64, blank=True, default='',
        help_text='Payment provider customer ID (or similar). Optional.',
    )

    # --- Restaurant profile (control center v2). All optional so existing
    # rows stay valid; `slug` names the restaurant's brand pack, cloud stack
    # and installers ("sultan-tandir").
    slug = models.CharField(
        max_length=40, blank=True, default='', db_index=True,
        help_text='Short stable name: lowercase letters, digits and dashes.',
    )
    city = models.CharField(max_length=120, blank=True, default='')
    country = models.CharField(
        max_length=2, blank=True, default='',
        help_text='ISO 3166-1 alpha-2, e.g. UZ or TR.',
    )
    time_zone = models.CharField(
        max_length=64, blank=True, default='',
        help_text='IANA time zone, e.g. Asia/Tashkent.',
    )
    phone = models.CharField(max_length=40, blank=True, default='')
    address = models.CharField(max_length=255, blank=True, default='')
    update_channel = models.CharField(
        max_length=40, blank=True, default='',
        help_text='Till update channel name (Releases); blank = none.',
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['org_name']
        constraints = [
            models.UniqueConstraint(
                fields=['slug'],
                condition=~models.Q(slug=''),
                name='tenant_unique_nonblank_slug',
            ),
        ]

    def __str__(self):
        return f'{self.org_name} ({self.email})'


class TenantContact(models.Model):
    """A person at the restaurant the vendor talks to."""

    class Role(models.TextChoices):
        OWNER = 'owner', 'Owner'
        MANAGER = 'manager', 'Manager'
        ACCOUNTANT = 'accountant', 'Accountant'
        TECHNICIAN = 'technician', 'Technician'
        OTHER = 'other', 'Other'

    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name='contacts',
    )
    name = models.CharField(max_length=120)
    role = models.CharField(
        max_length=16, choices=Role.choices, default=Role.OWNER,
    )
    phone = models.CharField(max_length=40, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    telegram = models.CharField(max_length=64, blank=True, default='')
    notes = models.CharField(max_length=500, blank=True, default='')
    is_primary = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_primary', 'name']

    def __str__(self):
        return f'{self.name} ({self.get_role_display()}, {self.tenant.org_name})'


class TenantNote(models.Model):
    """A dated support note about a restaurant (the 360° page's notes)."""

    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name='support_notes',
    )
    body = models.TextField()
    pinned = models.BooleanField(default=False)
    author = models.ForeignKey(
        'auth.User', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='tenant_notes',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-pinned', '-created_at']

    def __str__(self):
        return f'Note<{self.tenant.org_name} {self.created_at:%Y-%m-%d}>'


def _new_invite_code():
    """16-char URL-safe code. Length chosen to balance copy-pasteability
    (short enough to type from an email) with brute-force resistance
    (16 chars of base64url ≈ 96 bits)."""
    return secrets.token_urlsafe(12)[:16]


class InviteCode(models.Model):
    """One-shot ticket the customer redeems via /api/v1/register.

    Issued by staff in the Django admin, sent to the customer over
    whatever channel (email, Telegram, paper). After redemption it's
    bound to the resulting Tenant and the consumed_at timestamp is set;
    second redemption attempts return 409.
    """
    code = models.CharField(
        max_length=32, unique=True, default=_new_invite_code, db_index=True,
    )

    # The tenant the code created when redeemed. NULL until the customer
    # actually hits /register.
    tenant = models.ForeignKey(
        Tenant, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='invite_codes',
    )

    expires_at = models.DateTimeField(
        null=True, blank=True,
        help_text='If set, registrations with this code after this time are refused.',
    )
    consumed_at = models.DateTimeField(null=True, blank=True)

    # Optional pre-fill: lets staff sell to a specific customer ahead of
    # time. The wizard's `email` / `org_name` payload must match these
    # (case-insensitive) if set — protects against an invite being
    # intercepted and redeemed by someone else.
    intended_email = models.EmailField(blank=True, default='')
    intended_org_name = models.CharField(max_length=200, blank=True, default='')

    notes = models.TextField(blank=True, default='')
    revoked_at = models.DateTimeField(null=True, blank=True, db_index=True)
    revoked_by = models.ForeignKey(
        'auth.User', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='revoked_invites',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def is_consumed(self) -> bool:
        return self.consumed_at is not None

    def is_expired(self, *, now=None) -> bool:
        if self.expires_at is None:
            return False
        from django.utils import timezone
        return (now or timezone.now()) >= self.expires_at

    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    def __str__(self):
        if self.is_revoked():
            state = 'revoked'
        elif self.is_consumed():
            state = 'consumed'
        else:
            state = 'unused'
        return f'InviteCode<{self.code} {state}>'
