"""Django settings for the school office app.

Secrets, brand strings, and host-specific values come from the environment
(or a local .env file). Nothing secret is hardcoded here.
"""

import os
import secrets
import sys
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent

# Local development only. Production sets real environment variables on the host.
try:
    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env")
except ImportError:
    pass

RUNNING_TESTS = (
    "test" in sys.argv
    or os.environ.get("DJANGO_SETTINGS_MODULE", "").endswith("test_settings")
    or os.environ.get("KAROBAPAAR_TESTING") == "1"
)

DEBUG = os.environ.get("DJANGO_DEBUG", "0") == "1"

_PLACEHOLDER_MARKERS = (
    "change-me",
    "changeme",
    "replace-me",
    "your-secret",
    "your_secret",
    "placeholder",
    "example-secret",
    "todo",
)


def _is_placeholder(value):
    lowered = (value or "").strip().lower()
    if not lowered:
        return True
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def _require_secret(name):
    value = os.environ.get(name, "").strip()
    if not value or _is_placeholder(value):
        raise ImproperlyConfigured(
            f"{name} is missing or still a placeholder. "
            "Set a real value in the environment (or in .env for local development). "
            "Generate one with: python3 scripts/generate_secret_key.py"
        )
    return value


def _platform_hosted():
    """True on Cursor publish / Vercel / Lambda, or managed host without droplet config.

    Droplet/staging always sets ALLOWED_HOSTS. Cursor's host may inject DATABASE_URL
    and secrets without VERCEL* or ALLOWED_HOSTS — treat that as hosted so settings
    import never aborts and / can answer without a school DB.
    """
    if (
        os.environ.get("VERCEL")
        or os.environ.get("VERCEL_ENV")
        or os.environ.get("VERCEL_URL")
        or os.environ.get("VERCEL_REGION")
        or os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
        or os.environ.get("CURSOR_APP")
    ):
        return True
    if RUNNING_TESTS or os.environ.get("DJANGO_DEBUG", "0") == "1":
        return False
    # Production-like, but no droplet-style ALLOWED_HOSTS → managed publish host.
    if not os.environ.get("ALLOWED_HOSTS", "").strip():
        return True
    return False


def _host_from_env(*names):
    """First non-empty hostname from Vercel URL env vars (no scheme or path)."""
    for name in names:
        raw = (os.environ.get(name) or "").strip()
        if not raw:
            continue
        host = raw.removeprefix("https://").removeprefix("http://").split("/")[0].strip()
        if host:
            return host
    return ""


def _hosted_allowed_hosts():
    """Specific deploy hosts only — never "*" (that disables Host validation)."""
    hosts = []
    for name in (
        "VERCEL_URL",
        "VERCEL_BRANCH_URL",
        "VERCEL_PROJECT_PRODUCTION_URL",
        "CURSOR_APP_HOST",
        "HOST",
    ):
        host = _host_from_env(name)
        if host and host not in hosts:
            hosts.append(host)
    # Cursor Apps / Vercel: allow this product's shared suffix, not every Host.
    for extra in (
        "karo-bapaar.apps.grok.bot",
        ".apps.grok.bot",
        ".cursor.app",
        ".vercel.app",
        "localhost",
        "127.0.0.1",
    ):
        if extra not in hosts:
            hosts.append(extra)
    return hosts


_HOSTED = _platform_hosted()
# Middleware and WSGI read this; keep the name stable for runtime checks.
PLATFORM_HOSTED = _HOSTED

if RUNNING_TESTS:
    SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY") or secrets.token_urlsafe(64)
elif os.environ.get("DJANGO_SECRET_KEY", "").strip() and not _is_placeholder(
    os.environ.get("DJANGO_SECRET_KEY", "")
):
    SECRET_KEY = os.environ["DJANGO_SECRET_KEY"].strip()
elif DEBUG:
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY is not set. Create a local .env with a generated key: "
        "python3 scripts/generate_secret_key.py"
    )
elif _HOSTED:
    # No fixed key in source. Prefer the bound DJANGO_SECRET_KEY secret; if it is
    # not injected yet (settings import / cold boot), mint a process-local value
    # so the host can still open / without shipping a known signing key.
    SECRET_KEY = secrets.token_urlsafe(64)
else:
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY is required when DEBUG is off. "
        "Set it in the environment before starting the app."
    )

_allowed = os.environ.get("ALLOWED_HOSTS", "").strip()
if _allowed:
    ALLOWED_HOSTS = [host.strip() for host in _allowed.split(",") if host.strip()]
elif RUNNING_TESTS:
    ALLOWED_HOSTS = ["testserver", "localhost", "127.0.0.1", ".localhost"]
elif DEBUG:
    ALLOWED_HOSTS = ["localhost", "127.0.0.1", ".localhost"]
elif _HOSTED:
    # Cursor/Vercel injects deployment hosts; .vercel.app covers preview URLs.
    ALLOWED_HOSTS = _hosted_allowed_hosts()
else:
    raise ImproperlyConfigured(
        "ALLOWED_HOSTS is required when DEBUG is off. "
        "Set a comma-separated list, for example: school.example.com,.example.com"
    )

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "django_otp",
    "django_otp.plugins.otp_totp",
    "django_otp.plugins.otp_static",
    "axes",
    "rest_framework",
    "drf_spectacular",
    "school.apps.SchoolConfig",
    "workflow.apps.WorkflowConfig",
    "karobapaar.platform.apps.PlatformConfig",
]

MIDDLEWARE = [
    "school.middleware.HealthCheckMiddleware",
    # Hosted / and GET /login must not touch Postgres, sessions, or Axes.
    "school.middleware.HostedSafeRootMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "school.middleware.CloudflareClientIPMiddleware",
    "school.middleware.RequestLogMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django_otp.middleware.OTPMiddleware",
    "school.middleware.TenantMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "school.security_headers.SecurityHeadersMiddleware",
    "axes.middleware.AxesMiddleware",
]

ROOT_URLCONF = "karobapaar.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "school.context_processors.shell",
            ],
        },
    }
]

WSGI_APPLICATION = "karobapaar.wsgi.application"


def _database_from_url(url):
    parsed = urlparse(url)
    engine_map = {
        "postgres": "django.db.backends.postgresql",
        "postgresql": "django.db.backends.postgresql",
        "pgsql": "django.db.backends.postgresql",
        "mysql": "django.db.backends.mysql",
        "sqlite": "django.db.backends.sqlite3",
    }
    scheme = (parsed.scheme or "").split("+")[0]
    engine = engine_map.get(scheme)
    if engine is None:
        raise ImproperlyConfigured(
            "DATABASE_URL must start with postgres://, postgresql://, mysql://, or sqlite://"
        )
    if scheme == "sqlite":
        raw_path = parsed.path or ""
        if raw_path in ("", "/", ":memory:"):
            name = ":memory:" if raw_path == ":memory:" else str(BASE_DIR / "db.sqlite3")
        elif raw_path.startswith("/") and parsed.netloc in ("", "localhost"):
            # sqlite:////absolute/path → path "//absolute/path" or "/absolute/path"
            name = raw_path if raw_path.startswith("//") else raw_path
            name = "/" + name.lstrip("/")
        else:
            name = raw_path.lstrip("/")
        return {"ENGINE": engine, "NAME": name}
    return {
        "ENGINE": engine,
        "NAME": (parsed.path or "").lstrip("/"),
        "USER": parsed.username or "",
        "PASSWORD": parsed.password or "",
        "HOST": parsed.hostname or "",
        "PORT": str(parsed.port or ""),
    }


_database_url = os.environ.get("DATABASE_URL", "").strip()
if _database_url:
    if not RUNNING_TESTS and not DEBUG and _is_placeholder(_database_url):
        raise ImproperlyConfigured("DATABASE_URL looks like a placeholder. Set a real database URL.")
    DATABASES = {"default": _database_from_url(_database_url)}
    # Never let a slow/unreachable host DB block cold start or the first /.
    if DATABASES["default"]["ENGINE"] == "django.db.backends.postgresql":
        options = dict(DATABASES["default"].get("OPTIONS") or {})
        # psycopg connection kwargs (seconds).
        options.setdefault("connect_timeout", 3)
        DATABASES["default"]["OPTIONS"] = options
elif RUNNING_TESTS or DEBUG:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
            # Wait for a busy writer instead of failing both concurrent claims.
            "OPTIONS": {"timeout": 30},
        }
    }
elif _HOSTED:
    # cursor-app.json requests Postgres; the host sets DATABASE_URL at runtime.
    # Settings import during build may run before that URL exists — throwaway sqlite.
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": ":memory:",
        }
    }
else:
    raise ImproperlyConfigured(
        "DATABASE_URL is required when DEBUG is off. "
        "Example: postgres://USER:PASSWORD@HOST:5432/DBNAME"
    )

AUTH_USER_MODEL = "school.User"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "login"

# login_id is globally unique. Sign-in still uses the short username plus the host.
AUTHENTICATION_BACKENDS = [
    "axes.backends.AxesStandaloneBackend",
    "school.authentication.SchoolBackend",
]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 10},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
]

PASSWORD_HASHERS = ["django.contrib.auth.hashers.Argon2PasswordHasher"]
if RUNNING_TESTS:
    # Still Argon2, with a low cost so the suite stays fast.
    PASSWORD_HASHERS = ["school.hashers.FastArgon2PasswordHasher"]

BASE_DOMAIN = os.environ.get("BASE_DOMAIN", "").strip()
if not BASE_DOMAIN:
    if DEBUG or RUNNING_TESTS:
        BASE_DOMAIN = "localhost"
    elif _HOSTED:
        # Prefer the full deployment host. Never fall back to bare "vercel.app" —
        # that makes every *.vercel.app request look like a school slug and hits the DB.
        BASE_DOMAIN = _host_from_env(
            "VERCEL_PROJECT_PRODUCTION_URL",
            "VERCEL_URL",
            "VERCEL_BRANCH_URL",
            "CURSOR_APP_HOST",
            "HOST",
        ) or "karo-bapaar.apps.grok.bot"
    else:
        raise ImproperlyConfigured("BASE_DOMAIN is required when DEBUG is off.")

# Hosted publish: avoid DB-backed sessions before migrate has run.
if _HOSTED and not RUNNING_TESTS:
    SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"

# Do not set SESSION_COOKIE_DOMAIN. A parent-domain cookie would be sent to every school.
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 60 * 60 * 12  # 12 hours — morning office shift
SESSION_SAVE_EVERY_REQUEST = not (_HOSTED and not RUNNING_TESTS)
CSRF_COOKIE_HTTPONLY = False  # readable by same-origin JS for HTMX csrf header
CSRF_COOKIE_SAMESITE = "Lax"
_SECURE_COOKIES = os.environ.get("DJANGO_SECURE_COOKIES", "0" if DEBUG else "1") == "1"
SESSION_COOKIE_SECURE = _SECURE_COOKIES
CSRF_COOKIE_SECURE = _SECURE_COOKIES

AXES_FAILURE_LIMIT = 5
AXES_COOLOFF_TIME = timedelta(minutes=15)
# A list inside a list means username AND ip, not username OR ip.
# The username callable already prefixes the school slug.
AXES_LOCKOUT_PARAMETERS = [["username", "ip_address"]]
AXES_USERNAME_CALLABLE = "school.authentication.axes_username"
AXES_RESET_ON_SUCCESS = True

# Public brand and support copy (never hardcode the product name in templates).
BRAND_NAME = os.environ.get("BRAND_NAME", "Ednext365").strip() or "Ednext365"
SUPPORT_EMAIL = os.environ.get("SUPPORT_EMAIL", "support@example.com").strip() or "support@example.com"
SUPPORT_HOURS = os.environ.get("SUPPORT_HOURS", "Mon–Fri 08:00–18:00 IST").strip() or "Mon–Fri 08:00–18:00 IST"
LEGAL_ENTITY = os.environ.get(
    "LEGAL_ENTITY",
    "Example Education Technology Pvt Ltd (placeholder)",
).strip() or "Example Education Technology Pvt Ltd (placeholder)"
DATA_RETENTION_DAYS = int(os.environ.get("DATA_RETENTION_DAYS", "365"))
DATA_EXPORT_TTL_HOURS = int(os.environ.get("DATA_EXPORT_TTL_HOURS", "24"))
DATA_DELETION_HOLD_DAYS = int(os.environ.get("DATA_DELETION_HOLD_DAYS", "30"))
# Encrypted backups age out after this many days (see Compose backup service).
BACKUP_RETENTION_DAYS = int(os.environ.get("BACKUP_RETENTION_DAYS", "14"))
KAROBAPAAR_EXPORT_ROOT = os.environ.get("KAROBAPAAR_EXPORT_ROOT", "").strip()

OTP_TOTP_ISSUER = BRAND_NAME

# Two-factor (TOTP). Off everywhere by the owner's choice: sign-in is username + password.
# KAROBAPAAR_REQUIRE_OTP=1 turns it back on for school admins and platform staff.
# Local DEBUG may also set DJANGO_SKIP_SCHOOL_ADMIN_OTP=1.
_skip_school_otp = os.environ.get("DJANGO_SKIP_SCHOOL_ADMIN_OTP", "0") == "1"
SKIP_SCHOOL_ADMIN_OTP = bool(DEBUG and _skip_school_otp)
if RUNNING_TESTS:
    REQUIRE_OTP = os.environ.get("KAROBAPAAR_REQUIRE_OTP", "0") == "1"
    SCHOOL_ADMIN_OTP_REQUIRED = os.environ.get("SCHOOL_ADMIN_OTP_REQUIRED", "0") == "1"
else:
    REQUIRE_OTP = os.environ.get("KAROBAPAAR_REQUIRE_OTP", "0") == "1"
    SCHOOL_ADMIN_OTP_REQUIRED = REQUIRE_OTP and not SKIP_SCHOOL_ADMIN_OTP

REST_FRAMEWORK = {
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_AUTHENTICATION_CLASSES": ["karobapaar.platform.authentication.BearerTokenAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["karobapaar.platform.permissions.IsPlatformUser"],
    "DEFAULT_THROTTLE_RATES": {
        "platform": "60/min",
        "platform_sensitive": "10/min",
        "support": "60/min",
    },
    "EXCEPTION_HANDLER": "karobapaar.platform.exceptions.platform_exception_handler",
}

SPECTACULAR_SETTINGS = {
    "TITLE": f"{BRAND_NAME} platform API",
    "DESCRIPTION": "Tech-team API. Send Authorization: Bearer <token>.",
    "VERSION": "1.0.0",
}

LANGUAGE_CODE = "en-in"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
# Hosted functions often have a read-only app tree; collectstatic may use /tmp.
if _HOSTED and not RUNNING_TESTS:
    STATIC_ROOT = Path(os.environ.get("KAROBAPAAR_STATIC_ROOT", "/tmp/karobapaar-staticfiles"))
else:
    STATIC_ROOT = Path(os.environ.get("KAROBAPAAR_STATIC_ROOT", str(BASE_DIR / "staticfiles")))
# Announcement attachments live outside the web root; views stream them after ACL checks.
MEDIA_ROOT = Path(os.environ.get("KAROBAPAAR_MEDIA_ROOT", str(BASE_DIR / "media")))
# Data exports are temporary. Docker keeps them outside the media volume, so they are never backed up.
KAROBAPAAR_EXPORT_ROOT = os.environ.get("KAROBAPAAR_EXPORT_ROOT", "")
MEDIA_URL = ""  # never serve /media/ directly
if DEBUG or RUNNING_TESTS:
    _static_backend = "django.contrib.staticfiles.storage.StaticFilesStorage"
elif _HOSTED:
    # Cursor publish: compress without strict manifest cross-checks.
    # Manifest storage raises ValueError on missing hashed entries and crashes /.
    _static_backend = "whitenoise.storage.CompressedStaticFilesStorage"
else:
    # The image build must use this too: it writes the file list that the live app reads.
    _static_backend = "whitenoise.storage.CompressedManifestStaticFilesStorage"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": _static_backend},
}
# Vercel collects static during build; finders cover local/dev-server gaps on hosted.
if _HOSTED:
    WHITENOISE_USE_FINDERS = True
    try:
        Path(STATIC_ROOT).mkdir(parents=True, exist_ok=True)
    except OSError:
        # Read-only deploy FS must not abort settings import (that served a stub login).
        pass

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Behind Cloudflare + Caddy: trust the proxy proto/host headers.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True
# Set by docker-compose.yml only: requests then arrive from our Caddy, which passes X-Real-IP.
BEHIND_OWN_PROXY = os.environ.get("BEHIND_OWN_PROXY", "0") == "1"
_SECURE_SSL_REDIRECT = os.environ.get(
    "DJANGO_SECURE_SSL_REDIRECT",
    "0"
    if (DEBUG or RUNNING_TESTS or _HOSTED or os.environ.get("KAROBAPAAR_BUILD") == "1")
    else "1",
) == "1"
SECURE_SSL_REDIRECT = _SECURE_SSL_REDIRECT
# Hosted publish URLs terminate TLS at the edge; skip HSTS until a custom domain is set.
SECURE_HSTS_SECONDS = (
    0
    if (DEBUG or RUNNING_TESTS or _HOSTED)
    else int(os.environ.get("DJANGO_HSTS_SECONDS", "31536000"))
)
SECURE_HSTS_INCLUDE_SUBDOMAINS = not (DEBUG or RUNNING_TESTS or _HOSTED)
SECURE_HSTS_PRELOAD = not (DEBUG or RUNNING_TESTS or _HOSTED)
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"

# OpenAPI schema warnings are documentation noise, not deploy security failures.
SILENCED_SYSTEM_CHECKS = [
    "drf_spectacular.W001",
    "drf_spectacular.W002",
]

_csrf_default = (
    "http://127.0.0.1:8741,http://localhost:8741"
    if DEBUG or RUNNING_TESTS
    else ""
)
_csrf_from_env = [
    origin.strip()
    for origin in os.environ.get("CSRF_TRUSTED_ORIGINS", _csrf_default).split(",")
    if origin.strip()
]
# Wildcard school subdomains (Django 4+ supports https://*.example.com).
if BASE_DOMAIN and not (DEBUG or RUNNING_TESTS):
    for candidate in (
        f"https://{BASE_DOMAIN}",
        f"https://*.{BASE_DOMAIN}",
        f"https://admin.{BASE_DOMAIN}",
    ):
        if candidate not in _csrf_from_env:
            _csrf_from_env.append(candidate)
# Hosted: trust only this deployment's exact https origin(s), not every app on the suffix.
if _HOSTED and not (DEBUG or RUNNING_TESTS):
    for name in (
        "VERCEL_PROJECT_PRODUCTION_URL",
        "VERCEL_URL",
        "VERCEL_BRANCH_URL",
        "CURSOR_APP_HOST",
        "HOST",
    ):
        host = _host_from_env(name)
        if not host:
            continue
        origin = f"https://{host}"
        if origin not in _csrf_from_env:
            _csrf_from_env.append(origin)
    # Public app hostname for this project (not a secret).
    _app_origin = "https://karo-bapaar.apps.grok.bot"
    if _app_origin not in _csrf_from_env:
        _csrf_from_env.append(_app_origin)
CSRF_TRUSTED_ORIGINS = _csrf_from_env

# Optional: show sample usernames on the sign-in page (never passwords).
SHOW_DEMO_LOGINS = DEBUG and os.environ.get("SHOW_DEMO_LOGINS", "0") == "1"

# Staging banner (also shown on the login page). Empty = no banner.
TEST_BANNER_TEXT = os.environ.get("TEST_BANNER_TEXT", "").strip()

# Notifications (Phase 8a). Credentials for SES come only from the environment.
NOTIFY_EMAIL_BACKEND = os.environ.get("NOTIFY_EMAIL_BACKEND", "console").strip().lower()
NOTIFY_EMAIL_FROM = os.environ.get("NOTIFY_EMAIL_FROM", "").strip()
if NOTIFY_EMAIL_BACKEND not in ("console", "ses", "brevo"):
    raise ImproperlyConfigured("NOTIFY_EMAIL_BACKEND must be console, ses, or brevo.")
if NOTIFY_EMAIL_BACKEND == "brevo" and (
    _is_placeholder(os.environ.get("BREVO_API_KEY", "")) or _is_placeholder(NOTIFY_EMAIL_FROM)
):
    # Stop at startup: a half-set email service would lose password reset links quietly.
    raise ImproperlyConfigured("Brevo email needs real values for BREVO_API_KEY and NOTIFY_EMAIL_FROM.")
NOTIFY_EMAIL_FILE = os.environ.get("NOTIFY_EMAIL_FILE", "").strip()
NOTIFY_PUBLIC_BASE_URL = os.environ.get("NOTIFY_PUBLIC_BASE_URL", "").strip().rstrip("/")

# Address of a school's site, used in emailed links. {slug} is the school's short name.
if DEBUG or RUNNING_TESTS:
    _school_url = f"http://{{slug}}.{BASE_DOMAIN}:8741"
elif _HOSTED:
    _school_url = NOTIFY_PUBLIC_BASE_URL or f"https://{BASE_DOMAIN}"
else:
    _school_url = f"https://{{slug}}.{BASE_DOMAIN}"
SCHOOL_URL = os.environ.get("SCHOOL_URL", "").strip().rstrip("/") or _school_url
PASSWORD_RESET_TIMEOUT = 60 * 60  # an emailed reset link works for one hour

# AI helper for teachers. No key means it is off everywhere; each school also has its own limit.
AI_API_KEY = "" if RUNNING_TESTS else os.environ.get("ANTHROPIC_API_KEY", "").strip()
if _is_placeholder(AI_API_KEY):
    AI_API_KEY = ""
AI_MODEL = os.environ.get("AI_MODEL", "").strip() or "claude-haiku-5-5"
AI_EFFORT = os.environ.get("AI_EFFORT", "").strip() or "medium"

# Structured JSON logs to stdout (request id, school slug, user id — never names).
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "request_context": {
            "()": "school.logging_utils.RequestContextFilter",
        },
    },
    "formatters": {
        "json": {
            "()": "school.logging_utils.JsonFormatter",
        },
        "simple": {
            "format": "%(levelname)s %(name)s %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "filters": ["request_context"],
            "formatter": "json" if not (DEBUG or RUNNING_TESTS) else "simple",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": os.environ.get("LOG_LEVEL", "INFO"),
    },
    "loggers": {
        "django.request": {"level": "WARNING", "propagate": True},
        "django.security": {"level": "WARNING", "propagate": True},
        "karobapaar.request": {"level": "INFO", "propagate": False, "handlers": ["console"]},
        "karobapaar.notify": {"level": "INFO", "propagate": False, "handlers": ["console"]},
        "axes": {"level": "WARNING", "propagate": True},
    },
}

# Sentry (optional). Never send PII; scrub common sensitive keys.
_sentry_dsn = os.environ.get("SENTRY_DSN", "").strip()
if _sentry_dsn and not RUNNING_TESTS and not _is_placeholder(_sentry_dsn):
    import sentry_sdk
    from sentry_sdk.integrations.anthropic import AnthropicIntegration
    from sentry_sdk.integrations.django import DjangoIntegration

    def _sentry_before_send(event, hint):
        from school.logging_utils import scrub_value

        return scrub_value(event)

    sentry_sdk.init(
        dsn=_sentry_dsn,
        integrations=[DjangoIntegration()],
        # It reports failed AI calls together with the question and children's records.
        disabled_integrations=[AnthropicIntegration()],
        send_default_pii=False,
        traces_sample_rate=float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0.0")),
        environment=os.environ.get("SENTRY_ENVIRONMENT", os.environ.get("APP_ENV", "staging")),
        before_send=_sentry_before_send,
    )

# Fail fast in production if a required value is still a placeholder.
# Build-time collectstatic sets KAROBAPAAR_BUILD=1 and may use throwaways.
# Cursor/Vercel hosted apps derive ALLOWED_HOSTS / BASE_DOMAIN and receive
# DATABASE_URL from the platform (cursor-app.json → postgres); do not require
# those names in the process environment when hosted defaults already apply.
if not DEBUG and not RUNNING_TESTS and os.environ.get("KAROBAPAAR_BUILD") != "1" and not _HOSTED:
    for name in ("DJANGO_SECRET_KEY", "ALLOWED_HOSTS", "BASE_DOMAIN", "DATABASE_URL"):
        raw = os.environ.get(name, "").strip()
        if not raw or _is_placeholder(raw):
            raise ImproperlyConfigured(
                f"{name} is missing or still a placeholder while DEBUG is off."
            )
