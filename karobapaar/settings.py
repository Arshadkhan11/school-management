"""Settings for the KaroBapaar school office app.

Secrets and host-specific values come from the environment (or a local .env file).
Nothing secret is hardcoded here.
"""

import os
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


if RUNNING_TESTS:
    SECRET_KEY = os.environ.get(
        "DJANGO_SECRET_KEY",
        "test-only-throwaway-key-not-for-any-real-deployment",
    )
elif os.environ.get("DJANGO_SECRET_KEY", "").strip() and not _is_placeholder(
    os.environ.get("DJANGO_SECRET_KEY", "")
):
    SECRET_KEY = os.environ["DJANGO_SECRET_KEY"].strip()
elif DEBUG:
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY is not set. Create a local .env with a generated key: "
        "python3 scripts/generate_secret_key.py"
    )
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
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django_otp.middleware.OTPMiddleware",
    "school.middleware.TenantMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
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
elif RUNNING_TESTS or DEBUG:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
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

BASE_DOMAIN = os.environ.get("BASE_DOMAIN", "localhost" if (DEBUG or RUNNING_TESTS) else "")
if not BASE_DOMAIN and not RUNNING_TESTS:
    raise ImproperlyConfigured("BASE_DOMAIN is required when DEBUG is off.")

# Do not set SESSION_COOKIE_DOMAIN. A parent-domain cookie would be sent to every school.
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 60 * 60 * 24 * 14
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

OTP_TOTP_ISSUER = "KaroBapaar"

REST_FRAMEWORK = {
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_AUTHENTICATION_CLASSES": ["karobapaar.platform.authentication.BearerTokenAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["karobapaar.platform.permissions.IsPlatformUser"],
    "DEFAULT_THROTTLE_RATES": {
        "platform": "60/min",
        "platform_sensitive": "10/min",
    },
    "EXCEPTION_HANDLER": "karobapaar.platform.exceptions.platform_exception_handler",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "KaroBapaar platform API",
    "DESCRIPTION": "Tech-team API. Send Authorization: Bearer <token>.",
    "VERSION": "1.0.0",
}

LANGUAGE_CODE = "en-in"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

_csrf_default = (
    "http://127.0.0.1:8741,http://localhost:8741"
    if DEBUG or RUNNING_TESTS
    else ""
)
CSRF_TRUSTED_ORIGINS = [
    origin
    for origin in os.environ.get("CSRF_TRUSTED_ORIGINS", _csrf_default).split(",")
    if origin
]

# Optional: show sample usernames on the sign-in page (never passwords).
SHOW_DEMO_LOGINS = DEBUG and os.environ.get("SHOW_DEMO_LOGINS", "0") == "1"

# Fail fast in production if a required value is still a placeholder.
if not DEBUG and not RUNNING_TESTS:
    for name in ("DJANGO_SECRET_KEY", "ALLOWED_HOSTS", "BASE_DOMAIN", "DATABASE_URL"):
        raw = os.environ.get(name, "").strip()
        if not raw or _is_placeholder(raw):
            raise ImproperlyConfigured(
                f"{name} is missing or still a placeholder while DEBUG is off."
            )
