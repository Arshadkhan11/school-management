"""Resolve the school from the host, then enforce subscription and password rules."""

from __future__ import annotations

import logging
import os
import time
import uuid

from django.conf import settings
from django.contrib.auth import logout
from django.http import HttpResponseRedirect
from django.shortcuts import redirect, render

from .cloudflare import client_ip_from_request
from .models import School
from .tenancy import tenant_context

# These posts stay available when the school is read-only.
_READ_ONLY_ALLOWED = ("/login/", "/logout/", "/account/password/", "/account/reset/")
_PLATFORM_PREFIXES = (
    "/platform/",
    "/api/",
    "/admin/",
    "/login/",
    "/logout/",
    "/account/",
    "/static/",
    "/health",
    "/internal/",
)

request_logger = logging.getLogger("karobapaar.request")


def _is_hosted_runtime() -> bool:
    if getattr(settings, "PLATFORM_HOSTED", False):
        return True
    return bool(
        os.environ.get("VERCEL")
        or os.environ.get("VERCEL_ENV")
        or os.environ.get("VERCEL_URL")
        or os.environ.get("VERCEL_REGION")
        or os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
        or os.environ.get("CURSOR_APP")
    )


_hosted_db_ready = False


def _ensure_hosted_db():
    """Migrate after boot; optional one-time platform bootstrap — never at import."""
    global _hosted_db_ready
    if _hosted_db_ready or not _is_hosted_runtime():
        return
    try:
        from django.core.management import call_command

        call_command("migrate", "--noinput", verbosity=0)
        from school.hosted_bootstrap import ensure_platform_bootstrap

        ensure_platform_bootstrap()
        # Demo seed only when explicitly allowed — never auto-enable on hosted.
        if os.environ.get("ALLOW_DEMO_SEED", "") == "1":
            from school.models import User

            if not User.objects.filter(school__isnull=False).exists():
                from school.seed import seed_demo

                for _line in seed_demo(allow_production=True):
                    pass
        _hosted_db_ready = True
    except Exception:  # noqa: BLE001 — login page must still render
        request_logger.exception("hosted_db_ready_failed")


class HealthCheckMiddleware:
    """Answer /health first, before the host and HTTPS rules.

    Docker and Caddy ask from inside the server, so the host is 127.0.0.1 or app:8000.
    Those are rightly not in ALLOWED_HOSTS, and the reply says only up or down.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path == "/health" and request.method in ("GET", "HEAD"):
            from .views.health import health

            return health(request)
        return self.get_response(request)


class HostedSafeRootMiddleware:
    """On Cursor hosting, redirect / to login without touching the database.

    /login/ uses the real Django sign-in template (with username/password fields).
    DB migrate/seed runs lazily on the first request that needs it.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not _is_hosted_runtime():
            return self.get_response(request)
        path = request.path or "/"
        session_cookie = getattr(settings, "SESSION_COOKIE_NAME", "sessionid")
        has_session = session_cookie in request.COOKIES
        # Anonymous probe of / must not touch sessions or Postgres.
        # Signed-in users keep a session cookie — TenantMiddleware routes them home.
        if request.method == "GET" and (path == "/" or path == "") and not has_session:
            return HttpResponseRedirect("/login/")
        # Prepare DB for login and for any authenticated session traffic.
        if path.rstrip("/") == "/login" or request.method == "POST" or has_session:
            _ensure_hosted_db()
        return self.get_response(request)


def host_name(request):
    try:
        return request.get_host().split(":")[0].lower().rstrip(".")
    except Exception:  # noqa: BLE001 — DisallowedHost must not crash hosted /
        return (request.META.get("HTTP_HOST") or "localhost").split(":")[0].lower().rstrip(".")


def school_slug_from_host(host):
    """Return 'admin', a school slug, or None when the host is not one of ours."""
    base = settings.BASE_DOMAIN.lower().rstrip(".")
    if host == f"admin.{base}":
        return "admin"
    suffix = f".{base}"
    if host.endswith(suffix) and host != base:
        slug = host[: -len(suffix)]
        if slug and "." not in slug:
            return slug
    return None


class CloudflareClientIPMiddleware:
    """Rewrite REMOTE_ADDR from CF-Connecting-IP only when the peer is Cloudflare.

    Must run before django-axes and any rate limiter so one school's failures
    cannot lock every school behind the shared proxy IP.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        real_ip = client_ip_from_request(
            request.META, behind_proxy=settings.BEHIND_OWN_PROXY
        )
        if real_ip:
            request.META["REMOTE_ADDR"] = real_ip
            request.client_ip = real_ip
        else:
            request.client_ip = request.META.get("REMOTE_ADDR") or ""
        return self.get_response(request)


class RequestLogMiddleware:
    """Request ID middleware: accept or mint X-Request-ID, echo it, log it, tag Sentry.

    Never logs passwords, tokens, cookies, or request bodies.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from .logging_utils import request_id_context

        incoming = (request.headers.get("X-Request-ID") or "").strip()
        # Keep caller ids short and printable; otherwise mint a fresh one.
        if incoming and len(incoming) <= 128 and incoming.isascii() and incoming.replace("-", "").isalnum():
            request_id = incoming
        else:
            request_id = uuid.uuid4().hex
        request.request_id = request_id

        try:
            import sentry_sdk

            sentry_sdk.set_tag("request_id", request_id)
        except Exception:
            pass

        started = time.perf_counter()
        with request_id_context(request_id):
            response = self.get_response(request)
            duration_ms = int((time.perf_counter() - started) * 1000)
            response["X-Request-ID"] = request_id

            user = getattr(request, "user", None)
            user_id = "-"
            if user is not None and getattr(user, "is_authenticated", False):
                user_id = str(user.pk)

            school = getattr(request, "school", None)
            school_slug = school.slug if school is not None else (
                "admin" if getattr(request, "is_platform_host", False) else "-"
            )

            # A reset link is a key to the account, so it must not reach the logs.
            path = request.path
            if path.startswith("/account/reset/") and path.count("/") > 4:
                path = "/account/reset/[link]/"

            # Access line only — path/method/status/ids. No body, cookies, or Authorization.
            request_logger.info(
                "request",
                extra={
                    "request_id": request_id,
                    "school_slug": school_slug,
                    "user_id": user_id,
                    "path": path,
                    "method": request.method,
                    "status_code": response.status_code,
                    "duration_ms": duration_ms,
                    "client_ip": getattr(request, "client_ip", request.META.get("REMOTE_ADDR", "-")),
                },
            )
            return response


class TenantMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Health is host-agnostic: load balancers and Compose hit it without a school.
        if request.path == "/health" or request.path.startswith("/internal/"):
            request.school = None
            request.is_platform_host = request.path.startswith("/internal/")
            # Internal metrics still need a host that resolves; treat as platform-safe.
            if request.path.startswith("/internal/"):
                # Allow from any known host; authentication is enforced in the view.
                slug = school_slug_from_host(host_name(request))
                request.is_platform_host = slug == "admin"
                if slug and slug != "admin":
                    school = School.objects.filter(slug=slug).first()
                    request.school = school
                    if school is not None:
                        with tenant_context(school):
                            return self.get_response(request)
                return self.get_response(request)
            return self.get_response(request)

        host = host_name(request)
        slug = school_slug_from_host(host)
        request.school = None
        request.is_platform_host = False
        base = settings.BASE_DOMAIN.lower().rstrip(".")
        hosted = _is_hosted_runtime()
        if slug is None:
            # Publish apex (host == BASE_DOMAIN) has no school subdomain; still must
            # serve / and login for the host health check and first-time visitors.
            if host == base or hosted:
                user = getattr(request, "user", None)
                # After apex login as "sunrise:A184220", attach that school for the session.
                if (
                    hosted
                    and user is not None
                    and getattr(user, "is_authenticated", False)
                    and getattr(user, "school_id", None)
                    and not getattr(user, "is_platform_user", False)
                ):
                    school = user.school
                    request.school = school
                    request.is_platform_host = False
                    with tenant_context(school):
                        return self.school_host(request, school)
                request.is_platform_host = True
                return self.apex_host(request)
            return render(request, "404.html", status=404)
        if slug == "admin":
            request.is_platform_host = True
            return self.platform(request)
        try:
            school = School.objects.filter(slug=slug).first()
        except Exception:  # noqa: BLE001 — empty/unmigrated hosted DB must not crash /
            logging.getLogger("karobapaar.request").exception(
                "tenant_lookup_failed",
                extra={"school_slug": slug, "path": request.path},
            )
            if hosted or host == base or host.endswith(".vercel.app"):
                request.is_platform_host = True
                return self.apex_host(request)
            return render(request, "404.html", status=404)
        if school is None:
            if hosted or host == base:
                request.is_platform_host = True
                return self.apex_host(request)
            return render(request, "404.html", status=404)
        request.school = school
        with tenant_context(school):
            return self.school_host(request, school)

    def apex_host(self, request):
        """Cursor/Vercel apex URL: platform shell when no school user is signed in."""
        path = request.path
        user = request.user
        if path == "/":
            if user.is_authenticated and getattr(user, "is_platform_user", False):
                return redirect("platform_schools")
            return redirect("login")
        if not path.startswith(_PLATFORM_PREFIXES):
            return render(request, "404.html", status=404)
        denied = self.guard_user(request, school=None)
        if denied is not None:
            return denied
        return self.get_response(request)

    def platform(self, request):
        path = request.path
        if path == "/":
            if request.user.is_authenticated and request.user.is_platform_user:
                return redirect("platform_schools")
            return redirect("login")
        if not path.startswith(_PLATFORM_PREFIXES):
            return render(request, "404.html", status=404)
        denied = self.guard_user(request, school=None)
        if denied is not None:
            return denied
        return self.get_response(request)

    def school_host(self, request, school):
        if request.path.startswith("/admin/") or request.path.startswith("/api/") or request.path.startswith("/platform/"):
            return render(request, "404.html", status=404)
        user = request.user
        if user.is_authenticated:
            if user.is_platform_user or user.school_id is None:
                logout(request)
                return render(request, "403.html", status=403)
            if user.school_id != school.id:
                logout(request)
                return render(request, "403.html", status=403)
        state = school.access_state()
        if state == School.Access.BLOCKED:
            return render(request, "school/subscription_ended.html", status=403)
        if state == School.Access.READ_ONLY and request.method not in ("GET", "HEAD", "OPTIONS"):
            if not request.path.startswith(_READ_ONLY_ALLOWED):
                return render(request, "school/read_only.html", status=403)
        denied = self.guard_user(request, school=school)
        if denied is not None:
            return denied
        return self.get_response(request)

    def guard_user(self, request, school):
        user = request.user
        if not user.is_authenticated:
            return None
        path = request.path
        if (
            path.startswith("/logout")
            or path.startswith("/static/")
            or path == "/health"
            or path.startswith("/internal/")
        ):
            return None
        # Deactivate/archive must kill an existing session; login already rejects is_active=False.
        if not user.is_active or getattr(user, "is_archived", False):
            logout(request)
            return redirect("login")
        if user.must_change_password and not path.startswith("/account/password/"):
            return redirect("password_change")
        if school is None and user.is_platform_user and not path.startswith("/account/"):
            return self.guard_platform_otp(request, user)
        if school is None and not user.is_platform_user:
            logout(request)
            return render(request, "403.html", status=403)
        if school is not None:
            denied = self.guard_school_otp(request, user)
            if denied is not None:
                return denied
            return self.guard_parent_consent(request, user)
        return None

    def guard_school_otp(self, request, user):
        """School admin must enrol+verify. Coordinators verify only if they enrolled."""
        if not getattr(settings, "REQUIRE_OTP", True):
            return None
        path = request.path
        if path.startswith("/account/otp/"):
            return None
        from school.otp import user_must_use_school_otp, user_needs_otp_enrol

        if user_needs_otp_enrol(user):
            return redirect("school_otp_enroll")
        if user_must_use_school_otp(user) and not user.is_verified():
            return redirect("school_otp")
        return None

    def guard_parent_consent(self, request, user):
        """Parents must accept the current privacy notice before child data pages.

        Until they accept, only the consent flow, logout, and static files are reachable.
        """
        path = request.path
        if path.startswith(("/consent/", "/logout", "/static/")):
            return None
        from school.models import User
        from school.privacy import parent_needs_consent

        if user.role != User.Role.PARENT:
            return None
        if parent_needs_consent(user):
            return redirect("consent_gate")
        return None

    def guard_platform_otp(self, request, user):
        if not getattr(settings, "REQUIRE_OTP", True):
            return None
        path = request.path
        if path.startswith("/login/"):
            return None
        from django_otp import devices_for_user

        confirmed = any(getattr(device, "confirmed", True) for device in devices_for_user(user, confirmed=True))
        if not confirmed:
            if path.startswith("/platform/otp/enroll/"):
                return None
            return redirect("platform_otp_enroll")
        if not user.is_verified():
            if path.startswith("/platform/otp/") and not path.startswith("/platform/otp/enroll/"):
                return None
            return redirect("platform_otp")
        return None
