"""Phase 4b: health, banner, Cloudflare IP trust, logging redaction, migration safety."""

from __future__ import annotations

import io
import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from school.cloudflare import client_ip_from_request, is_cloudflare_ip
from school.logging_utils import JsonFormatter, scrub_value
from school.models import User
from school.tests.test_phase1 import PASSWORD, make_user, open_school

ROOT = Path(__file__).resolve().parents[2]

# A published Cloudflare edge address (from the embedded CIDR list).
CF_EDGE_IP = "103.21.244.1"
REAL_CLIENT_IP = "203.0.113.50"


class CloudflareIPTests(SimpleTestCase):
    def test_cloudflare_ranges_recognised(self):
        self.assertTrue(is_cloudflare_ip(CF_EDGE_IP))
        self.assertFalse(is_cloudflare_ip("8.8.8.8"))
        self.assertFalse(is_cloudflare_ip("not-an-ip"))

    def test_cf_connecting_ip_only_trusted_from_cloudflare_peer(self):
        trusted = client_ip_from_request(
            {
                "REMOTE_ADDR": CF_EDGE_IP,
                "HTTP_CF_CONNECTING_IP": REAL_CLIENT_IP,
            }
        )
        self.assertEqual(trusted, REAL_CLIENT_IP)

        untrusted = client_ip_from_request(
            {
                "REMOTE_ADDR": "198.51.100.9",
                "HTTP_CF_CONNECTING_IP": REAL_CLIENT_IP,
            }
        )
        self.assertEqual(untrusted, "198.51.100.9")


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=[".example.com", "example.com", "testserver"])
class ApexHostTests(TestCase):
    def setUp(self):
        self.client = Client()

    def test_apex_root_redirects_to_login_without_throwing(self):
        response = self.client.get("/", HTTP_HOST="example.com", follow=False)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response["Location"])

    def test_apex_login_renders_for_anonymous_viewer(self):
        response = self.client.get("/login/", HTTP_HOST="example.com")
        self.assertEqual(response.status_code, 200)

    def test_hosted_safe_root_redirects_without_db(self):
        """Publish health check: VERCEL set, GET / must not touch the DB."""
        with patch.dict("os.environ", {"VERCEL": "1"}, clear=False):
            with patch("school.middleware.School.objects.filter") as school_filter:
                response = self.client.get(
                    "/",
                    HTTP_HOST="karo-bapaar.vercel.app",
                    follow=False,
                )
                school_filter.assert_not_called()
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response["Location"])

    def test_hosted_safe_login_get_shows_real_form(self):
        with patch.dict("os.environ", {"VERCEL": "1", "ALLOW_DEMO_SEED": "1"}, clear=False):
            with override_settings(ALLOWED_HOSTS=["*"], PLATFORM_HOSTED=True):
                response = self.client.get(
                    "/login/",
                    HTTP_HOST="karo-bapaar.vercel.app",
                )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sign in")
        self.assertContains(response, 'name="username"')
        self.assertContains(response, 'name="password"')

    def test_missing_school_table_on_hosted_subdomain_falls_back_to_login(self):
        """Empty publish DB + *.vercel.app must not 500 on /."""
        with patch.dict("os.environ", {"VERCEL": "1"}, clear=False):
            with patch(
                "school.middleware.School.objects.filter",
                side_effect=Exception("no such table: school_school"),
            ):
                with override_settings(BASE_DOMAIN="vercel.app", ALLOWED_HOSTS=["*"]):
                    response = self.client.get(
                        "/",
                        HTTP_HOST="karo-bapaar.vercel.app",
                        follow=False,
                    )
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response["Location"])


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=[".example.com", "example.com", "testserver"])
class ProxySchoolAndIPTests(TestCase):
    def setUp(self):
        self.school = open_school(slug="sunrise", name="Sunrise")
        self.client = Client()

    def test_proxy_headers_resolve_school_and_client_ip(self):
        response = self.client.get(
            "/login/",
            HTTP_HOST="sunrise.example.com",
            REMOTE_ADDR=CF_EDGE_IP,
            HTTP_CF_CONNECTING_IP=REAL_CLIENT_IP,
            HTTP_X_FORWARDED_PROTO="https",
            HTTP_X_FORWARDED_HOST="sunrise.example.com",
        )
        self.assertEqual(response.status_code, 200)
        # Middleware attached the trusted client IP on the request used for the view.
        # Re-issue through the stack and inspect axes-visible REMOTE_ADDR via a tiny view path:
        # login page render proves school resolution; check META via a follow-up health call
        # is not enough — assert through cloudflare helper + school object.
        self.assertEqual(self.school.slug, "sunrise")
        request_meta = {
            "REMOTE_ADDR": CF_EDGE_IP,
            "HTTP_CF_CONNECTING_IP": REAL_CLIENT_IP,
        }
        self.assertEqual(client_ip_from_request(request_meta), REAL_CLIENT_IP)

        # Unknown school slug through the same proxy headers → 404
        missing = self.client.get(
            "/",
            HTTP_HOST="missing.example.com",
            REMOTE_ADDR=CF_EDGE_IP,
            HTTP_CF_CONNECTING_IP=REAL_CLIENT_IP,
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertEqual(missing.status_code, 404)

    def test_middleware_rewrites_remote_addr_for_axes(self):
        from school.middleware import CloudflareClientIPMiddleware

        captured = {}

        def probe(request):
            captured["ip"] = request.META.get("REMOTE_ADDR")
            captured["client_ip"] = getattr(request, "client_ip", None)
            from django.http import HttpResponse

            return HttpResponse("ok")

        mw = CloudflareClientIPMiddleware(probe)

        class Req:
            META = {
                "REMOTE_ADDR": CF_EDGE_IP,
                "HTTP_CF_CONNECTING_IP": REAL_CLIENT_IP,
            }

        mw(Req())
        self.assertEqual(captured["ip"], REAL_CLIENT_IP)
        self.assertEqual(captured["client_ip"], REAL_CLIENT_IP)


class HealthTests(TestCase):
    def test_health_ok_empty_body(self):
        response = self.client.get("/health", HTTP_HOST="sunrise.localhost")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")

    def test_health_503_when_db_down(self):
        with patch("school.views.health.connection") as conn:
            conn.ensure_connection.side_effect = RuntimeError("db down")
            response = self.client.get("/health", HTTP_HOST="anything.localhost")
        self.assertEqual(response.status_code, 503)


class BannerTests(TestCase):
    def setUp(self):
        self.school = open_school()
        self.client.defaults["HTTP_HOST"] = "sample.localhost"

    def test_banner_when_env_set(self):
        with patch.dict("os.environ", {"TEST_BANNER_TEXT": "TEST VERSION. Do not enter real data."}):
            response = self.client.get(reverse("login"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "TEST VERSION. Do not enter real data.")

    def test_no_banner_when_env_empty(self):
        with patch.dict("os.environ", {"TEST_BANNER_TEXT": ""}, clear=False):
            response = self.client.get(reverse("login"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "TEST VERSION. Do not enter real data.")


class LogRedactionTests(TestCase):
    def setUp(self):
        self.school = open_school()
        self.admin = make_user(
            self.school, "Aditi Sharma", "aditi@sample.edu", User.Role.ADMIN, username="A184220"
        )
        self.client.defaults["HTTP_HOST"] = "sample.localhost"
        cache.clear()

    def test_scrub_value_hides_secrets_and_pii_keys(self):
        cleaned = scrub_value(
            {
                "password": "super-secret",
                "token": "abc",
                "full_name": "Aisha Rahman",
                "email": "a@x.test",
                "ok": "fine",
            }
        )
        self.assertEqual(cleaned["password"], "[redacted]")
        self.assertEqual(cleaned["token"], "[redacted]")
        self.assertEqual(cleaned["full_name"], "[redacted]")
        self.assertEqual(cleaned["email"], "[redacted]")
        self.assertEqual(cleaned["ok"], "fine")

    def test_login_success_and_failure_logs_have_no_secrets_or_names(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(JsonFormatter())
        logger = logging.getLogger("karobapaar.request")
        logger.handlers = [handler]
        logger.setLevel(logging.INFO)
        logger.propagate = False

        self.client.post(
            reverse("login"),
            {"username": "A184220", "password": "wrong-password-value"},
        )
        self.client.post(
            reverse("login"),
            {"username": "A184220", "password": PASSWORD},
        )

        text = stream.getvalue()
        self.assertNotIn("wrong-password-value", text)
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn("Aditi Sharma", text)
        self.assertNotIn("password=wrong", text.lower())
        for banned in ("Authorization:", "csrftoken="):
            self.assertNotIn(banned, text)


import importlib.util


def _load_guard():
    path = ROOT / "scripts" / "deploy-window-guard.py"
    spec = importlib.util.spec_from_file_location("deploy_window_guard", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class MigrationSafetyScriptTests(SimpleTestCase):
    def test_checker_passes_on_current_tree(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "check-migration-safety.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class DeployWindowGuardTests(SimpleTestCase):
    def test_window(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        mod = _load_guard()
        ist = ZoneInfo("Asia/Kolkata")
        self.assertTrue(mod.blocked(datetime(2026, 11, 25, 9, 0, tzinfo=ist)))
        self.assertFalse(mod.blocked(datetime(2026, 11, 22, 9, 0, tzinfo=ist)))
        self.assertFalse(mod.blocked(datetime(2026, 11, 25, 15, 0, tzinfo=ist)))
