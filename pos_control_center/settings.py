"""Settings for the POS control center.

This is a separate Django project (NOT alpha_pos). It runs on a vendor-
operated VPS and is the central authority for all alpha_pos installs in
the field: issues license keys, records heartbeats, holds the
suspend/resume + banner-message admin actions.

Plan: /home/cosmic/.claude/plans/kind-gliding-kay.md
"""

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from corsheaders.defaults import default_headers

BASE_DIR = Path(__file__).resolve().parent.parent

DEBUG = os.environ.get("DEBUG", "False").lower() in ("true", "1", "yes")

# Mirror the alpha_pos pattern: dev-only fallback SECRET_KEY, hard-fail in
# production. The control center holds every customer's license key hash;
# losing the SECRET_KEY would not directly leak keys (they're sha256'd),
# but it's still the cookie-signing key for the Django admin.
SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = "django-insecure-dev-only-control-center-key"
    else:
        raise ImproperlyConfigured(
            "SECRET_KEY environment variable must be set when DEBUG is False."
        )

if DEBUG:
    ALLOWED_HOSTS = ["*"]
else:
    ALLOWED_HOSTS = os.environ.get("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")


INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "corsheaders",
    "tenants",
    "licenses",
    "billing",
    "vendor_api",
    "brands",
    "servers",
    "installs",
    "releases",
]

MIDDLEWARE = [
    # CORS first (before any response-generating middleware) so the control-center
    # API answers cross-origin calls from the dashboard frontend.
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Serves admin static files in production without a separate web server.
    # Must sit directly after SecurityMiddleware per WhiteNoise docs.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# CORS is open in local development only. Production is fail-closed unless the
# dashboard origins are explicitly configured; same-origin clients need no entry.
CORS_ALLOW_ALL_ORIGINS = DEBUG or os.environ.get(
    "CORS_ALLOW_ALL_ORIGINS",
    "False",
).lower() in ("true", "1", "yes")
CORS_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.environ.get("CORS_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
]
CORS_ALLOW_CREDENTIALS = False
CORS_ALLOW_HEADERS = (*default_headers, "idempotency-key")
CORS_EXPOSE_HEADERS = ["Retry-After", "Content-Disposition", "X-Content-SHA256"]

ROOT_URLCONF = "pos_control_center.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "pos_control_center.wsgi.application"


# SQLite locally; Postgres in production via DB_ENGINE=django.db.backends.postgresql.
# CONN_MAX_AGE keeps the connection warm between requests instead of
# reconnecting on every heartbeat — drops a noticeable chunk of p95 latency.
if os.environ.get("DB_ENGINE"):
    DATABASES = {
        "default": {
            "ENGINE": os.environ["DB_ENGINE"],
            "NAME": os.environ.get("DB_NAME", "pos_control_center"),
            "USER": os.environ.get("DB_USER", "pos_control_center"),
            "PASSWORD": os.environ.get("DB_PASSWORD", ""),
            "HOST": os.environ.get("DB_HOST", "db"),
            "PORT": os.environ.get("DB_PORT", "5432"),
            "CONN_MAX_AGE": int(os.environ.get("DB_CONN_MAX_AGE", "60")),
            "CONN_HEALTH_CHECKS": True,
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }


AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# WhiteNoise: hashed + gzip/brotli-compressed static files so the admin
# dashboard loads its CSS/JS straight from gunicorn.
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Production hardening — matches the patterns used by alpha_pos.
if not DEBUG:
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_BROWSER_XSS_FILTER = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"
    X_FRAME_OPTIONS = "DENY"
    # Only redirect to HTTPS when explicitly opted in, so a reverse-proxy
    # deployment (the typical one) doesn't end up in a redirect loop.
    SECURE_SSL_REDIRECT = os.environ.get("SECURE_SSL_REDIRECT", "False").lower() in (
        "true",
        "1",
        "yes",
    )
    # Trust X-Forwarded-Proto from a known-good reverse proxy terminating TLS.
    # Configure only when actually behind such a proxy.
    if os.environ.get("TRUST_FORWARDED_PROTO", "").lower() in ("true", "1", "yes"):
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True

# Admin login posts a CSRF-protected form; Django 4+ checks Origin against
# this list. Set to the dashboard's public origin(s) when serving over HTTPS
# behind a proxy, e.g. CSRF_TRUSTED_ORIGINS=https://control.example.com
CSRF_TRUSTED_ORIGINS = [
    o.strip()
    for o in os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",")
    if o.strip()
]

# Logging: console handler so register/heartbeat logger.exception() output
# lands in `docker logs` (and journald / systemd) rather than being swallowed.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {
            "format": "{asctime} {levelname} {name}: {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": os.environ.get("LOG_LEVEL", "INFO"),
    },
}

# Ed25519 private key (hex) used to sign perpetual-unlock files for
# customers if the vendor ever shuts down. NEVER commit this. In
# production this should live in a hardware vault, NOT on the control-
# center server — the dashboard's "Generate perpetual unlock" action
# accepts the signed file pasted in, it does not sign on-the-fly.
LICENSE_VENDOR_PRIVATE_KEY = os.environ.get("LICENSE_VENDOR_PRIVATE_KEY", "")

# Public counterpart — embedded in every alpha_pos build so installs can
# verify unlock signatures. Surfaced here only for the dashboard to
# display alongside generated unlock files.
LICENSE_VENDOR_PUBLIC_KEY = os.environ.get("LICENSE_VENDOR_PUBLIC_KEY", "")

# --- Payment providers (top-ups credit the tenant's prepaid balance) ---
# All credits flow in through the payment provider webhooks — the control
# center has no manual top-up form. Click.uz merchant credentials:
CLICK_SERVICE_ID = os.environ.get("CLICK_SERVICE_ID", "")
CLICK_MERCHANT_ID = os.environ.get("CLICK_MERCHANT_ID", "")
CLICK_SECRET_KEY = os.environ.get("CLICK_SECRET_KEY", "")
# Payme.uz (Paycom) merchant key:
PAYME_MERCHANT_KEY = os.environ.get("PAYME_MERCHANT_KEY", "")

# Vendor API policy. Heartbeat health is centralized here so portfolio views,
# filtering, and alerting all use the same definition.
HEARTBEAT_ONLINE_MINUTES = int(os.environ.get("HEARTBEAT_ONLINE_MINUTES", "10"))
HEARTBEAT_DELAYED_MINUTES = int(os.environ.get("HEARTBEAT_DELAYED_MINUTES", "30"))
VENDOR_ACCESS_TOKEN_SECONDS = int(os.environ.get("VENDOR_ACCESS_TOKEN_SECONDS", "900"))
VENDOR_REFRESH_TOKEN_SECONDS = int(
    os.environ.get("VENDOR_REFRESH_TOKEN_SECONDS", "604800")
)
VENDOR_LOGIN_WINDOW_SECONDS = int(os.environ.get("VENDOR_LOGIN_WINDOW_SECONDS", "900"))
VENDOR_LOGIN_MAX_ATTEMPTS = int(os.environ.get("VENDOR_LOGIN_MAX_ATTEMPTS", "5"))
VENDOR_API_PAGE_SIZE = int(os.environ.get("VENDOR_API_PAGE_SIZE", "50"))
VENDOR_API_MAX_PAGE_SIZE = int(os.environ.get("VENDOR_API_MAX_PAGE_SIZE", "200"))
DEPLOYMENT_VERSION = os.environ.get("DEPLOYMENT_VERSION", "")
TRUST_FORWARDED_FOR = os.environ.get(
    "TRUST_FORWARDED_FOR",
    "False",
).lower() in ("true", "1", "yes")

# --- Control center v2 (docs/API_V2.md) ---------------------------------------
# Early renewal: charge the next period this many days before paid_through when
# the wallet covers it, so an outage across the renewal moment cannot lock a
# paying restaurant (capped at half a period).
BILLING_RENEW_AHEAD_DAYS = int(os.environ.get("BILLING_RENEW_AHEAD_DAYS", "3"))
# Fleet board / portfolio chips.
FLEET_QUIET_HOURS = int(os.environ.get("FLEET_QUIET_HOURS", "24"))
FLEET_EXPIRING_DAYS = int(os.environ.get("FLEET_EXPIRING_DAYS", "7"))
FLEET_BACKUP_MAX_AGE_HOURS = int(os.environ.get("FLEET_BACKUP_MAX_AGE_HOURS", "36"))
FLEET_SLOW_MS = int(os.environ.get("FLEET_SLOW_MS", "1500"))
# BALANCE_LOW only when the uncovered charge is this close.
FLEET_BALANCE_LOW_DAYS = int(os.environ.get("FLEET_BALANCE_LOW_DAYS", "30"))
# Install codes (public redeem endpoint).
INSTALL_CODE_DEFAULT_HOURS = int(os.environ.get("INSTALL_CODE_DEFAULT_HOURS", "72"))
INSTALL_REDEEM_WINDOW_SECONDS = int(
    os.environ.get("INSTALL_REDEEM_WINDOW_SECONDS", "900")
)
INSTALL_REDEEM_MAX_FAILURES = int(os.environ.get("INSTALL_REDEEM_MAX_FAILURES", "10"))
# Public origin of this service (links in install codes, agent commands,
# update manifests). Blank = taken from the request.
CONTROL_PUBLIC_URL = os.environ.get("CONTROL_PUBLIC_URL", "").rstrip("/")
# AES-256-GCM key for secrets kept at rest (branch tokens, stack logins, install
# codes): 32 bytes, urlsafe base64. Generate: python manage.py generate_secrets_key
# Blank = derived from SECRET_KEY (works, but rotating SECRET_KEY then makes the
# stored secrets unreadable; set a dedicated key in production). Old keys stay
# readable when listed in CONTROL_SECRETS_OLD_KEYS (comma separated).
CONTROL_SECRETS_KEY = os.environ.get("CONTROL_SECRETS_KEY", "")
CONTROL_SECRETS_OLD_KEYS = [
    key.strip()
    for key in os.environ.get("CONTROL_SECRETS_OLD_KEYS", "").split(",")
    if key.strip()
]
# Where built installers, uploaded releases and other large files live. Must be
# a persistent volume in Docker.
CONTROL_FILES_ROOT = Path(
    os.environ.get("CONTROL_FILES_ROOT", str(BASE_DIR / "var"))
)
# A folder on this server whose files may be registered as releases without an
# upload (scp the setup there, then "register a server file").
RELEASES_IMPORT_DIR = os.environ.get("RELEASES_IMPORT_DIR", "")
# The tufup update repository (desktop engine updates), read-only.
UPDATE_REPO_DIR = os.environ.get("UPDATE_REPO_DIR", "")
# Linux till binary able to render `--snapshot` previews of a brand pack.
TILL_SNAPSHOT_BINARY = os.environ.get("TILL_SNAPSHOT_BINARY", "")
# Brand packs are small (contract max 8 MiB); releases may be big.
BRAND_PACK_MAX_BYTES = 8 * 1024 * 1024
RELEASE_UPLOAD_MAX_BYTES = int(
    os.environ.get("RELEASE_UPLOAD_MAX_BYTES", str(600 * 1024 * 1024))
)
FILE_UPLOAD_MAX_MEMORY_SIZE = 4 * 1024 * 1024

if not 0 < HEARTBEAT_ONLINE_MINUTES < HEARTBEAT_DELAYED_MINUTES:
    raise ImproperlyConfigured(
        "Heartbeat thresholds must satisfy 0 < online < delayed."
    )
if not 0 < VENDOR_ACCESS_TOKEN_SECONDS <= VENDOR_REFRESH_TOKEN_SECONDS:
    raise ImproperlyConfigured(
        "Vendor token lifetimes must satisfy 0 < access <= refresh."
    )
if VENDOR_LOGIN_WINDOW_SECONDS <= 0 or VENDOR_LOGIN_MAX_ATTEMPTS <= 0:
    raise ImproperlyConfigured("Vendor login throttling values must be positive.")
if not 0 < VENDOR_API_PAGE_SIZE <= VENDOR_API_MAX_PAGE_SIZE:
    raise ImproperlyConfigured(
        "Vendor pagination must satisfy 0 < default page size <= maximum."
    )


# --- Email (warning + lockout notifications) ----------------------------------
# Sent by `python manage.py bill_subscriptions` (run daily from cron). In
# development the console backend prints emails to stdout; in production set
# EMAIL_HOST / EMAIL_HOST_USER / EMAIL_HOST_PASSWORD via env and the SMTP
# backend takes over automatically.
EMAIL_HOST = os.environ.get("EMAIL_HOST", "")
if EMAIL_HOST:
    EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
    EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
    EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
    EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "True").lower() in (
        "true",
        "1",
        "yes",
    )
    EMAIL_USE_SSL = os.environ.get("EMAIL_USE_SSL", "False").lower() in (
        "true",
        "1",
        "yes",
    )
    EMAIL_TIMEOUT = int(os.environ.get("EMAIL_TIMEOUT", "15"))
else:
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
DEFAULT_FROM_EMAIL = os.environ.get(
    "DEFAULT_FROM_EMAIL",
    "POS Control Center <noreply@control.local>",
)
