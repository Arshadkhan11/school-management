"""Server setup: health check, visitor address, Brevo email, and no fixed passwords."""

import io
import json
import os
import re
import subprocess
import sys
import urllib.error
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from school.cloudflare import CLOUDFLARE_IPV4_CIDRS, CLOUDFLARE_IPV6_CIDRS
from school.middleware import CloudflareClientIPMiddleware
from school.notify_providers import BrevoEmailProvider, get_email_provider

ROOT = Path(settings.BASE_DIR)
CADDY = "172.18.0.4"
FAKE_KEY = "unit-test-key"


@override_settings(ALLOWED_HOSTS=[".example.com"], SECURE_SSL_REDIRECT=True)
class HealthCheckTests(TestCase):
    def test_docker_and_caddy_can_ask_from_inside(self):
        for host in ("127.0.0.1:8000", "app:8000"):
            page = self.client.get("/health", headers={"host": host})
            self.assertEqual((page.status_code, page.content), (200, b""), host)

    def test_every_other_page_still_checks_the_host(self):
        self.assertEqual(self.client.get("/login/", headers={"host": "app:8000"}).status_code, 400)


class VisitorAddressTests(SimpleTestCase):
    def seen(self, peer, **headers):
        request = RequestFactory().get("/", REMOTE_ADDR=peer, headers=headers)
        CloudflareClientIPMiddleware(lambda r: HttpResponse())(request)
        return request.META["REMOTE_ADDR"]

    @override_settings(BEHIND_OWN_PROXY=True)
    def test_address_comes_from_our_caddy(self):
        self.assertEqual(self.seen(CADDY, x_real_ip="49.36.1.2"), "49.36.1.2")
        self.assertEqual(self.seen(CADDY, x_real_ip="nonsense"), CADDY)
        self.assertEqual(self.seen("8.8.8.8", x_real_ip="49.36.1.2"), "8.8.8.8")
        # Caddy judges this header, so on its own it means nothing here.
        self.assertEqual(self.seen(CADDY, cf_connecting_ip="6.6.6.6"), CADDY)

    @override_settings(BEHIND_OWN_PROXY=False)
    def test_ignored_without_our_proxy(self):
        self.assertEqual(self.seen(CADDY, x_real_ip="49.36.1.2"), CADDY)

    def test_caddy_trusts_the_same_cloudflare_list(self):
        line = re.search(r"trusted_proxies static (.*)", (ROOT / "deploy/Caddyfile").read_text()).group(1)
        self.assertEqual(set(line.split()), {*CLOUDFLARE_IPV4_CIDRS, *CLOUDFLARE_IPV6_CIDRS})


class BrevoTests(SimpleTestCase):
    env = {"NOTIFY_EMAIL_BACKEND": "brevo", "BREVO_API_KEY": FAKE_KEY, "NOTIFY_EMAIL_FROM": "no-reply@s.test"}

    def send(self, **mock):
        with patch.dict(os.environ, self.env), patch("urllib.request.urlopen", **mock) as call:
            provider = get_email_provider()
            self.assertIsInstance(provider, BrevoEmailProvider)
            result = provider.send(to_email="p@home.test", subject="Hi", body="Text", school_slug="s")
        return result, call.call_args[0][0]

    def test_sends_over_https(self):
        result, request = self.send(return_value=io.BytesIO(b'{"messageId": "<abc>"}'))
        self.assertTrue(result.ok)
        self.assertEqual(result.provider_message_id, "<abc>")
        self.assertEqual(request.full_url, "https://api.brevo.com/v3/smtp/email")
        self.assertEqual(request.get_header("Api-key"), FAKE_KEY)
        sent = json.loads(request.data)
        self.assertEqual(sent["to"][0]["email"], "p@home.test")
        self.assertEqual((sent["sender"]["email"], sent["textContent"]), ("no-reply@s.test", "Text"))

    def test_failures_are_retried_and_give_nothing_away(self):
        refused = urllib.error.HTTPError("https://x", 401, "p@home.test", {}, io.BytesIO(b"p@home.test"))
        for error, text in ((refused, "brevo_http_401"), (TimeoutError("p@home.test"), "brevo_TimeoutError")):
            result, _ = self.send(side_effect=error)
            self.assertEqual((result.ok, result.error), (False, text))

    def test_app_does_not_start_with_example_values(self):
        env = {**os.environ, "DJANGO_DEBUG": "1", "NOTIFY_EMAIL_BACKEND": "brevo",
               "NOTIFY_EMAIL_FROM": "no-reply@s.test", "BREVO_API_KEY": "change-me-brevo-api-key"}
        result = subprocess.run(
            [sys.executable, "-c", "import karobapaar.test_settings"],
            cwd=ROOT, env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Brevo email needs real values", result.stderr)


class NoFixedPasswordTests(SimpleTestCase):
    def test_no_password_is_written_in_the_code(self):
        found = []
        rule = re.compile(r"""(set_password\(|PASSWORD\w*\s*=\s*|POSTGRES_PASSWORD:\s*|SECRET_KEY:\s*)f?["']?[A-Za-z0-9][\w!@#-]{5,}["']?""")
        allowed = re.compile(r"change-me|YOUR_PASSWORD|\$\{|secrets\.|os\.environ|set_password\((password|PASSWORD)\)|= *env\(|= f?.password_reset|_PASSWORD_ALPHABET")
        for folder in ("school", "workflow", "karobapaar", "scripts", "deploy", ".github"):
            for path in (ROOT / folder).rglob("*"):
                if path.suffix not in (".py", ".sh", ".yml") or path == Path(__file__):
                    continue
                for number, line in enumerate(path.read_text().splitlines(), 1):
                    if rule.search(line) and not allowed.search(line) and ("'" in line or '"' in line or path.suffix == ".yml"):
                        found.append(f"{path.relative_to(ROOT)}:{number}")
        self.assertEqual(found, [])


class LiveImageTests(SimpleTestCase):
    """The image is built with KAROBAPAAR_BUILD=1 and runs without it. Both must agree."""

    def run_live(self, code, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("KAROBAPAAR_", "NOTIFY_", "BREVO_"))}
        env.update(
            DJANGO_SETTINGS_MODULE="karobapaar.settings", DJANGO_DEBUG="0", DJANGO_SECRET_KEY=os.urandom(40).hex(),
            ALLOWED_HOSTS=".live.test", BASE_DOMAIN="live.test", CSRF_TRUSTED_ORIGINS="https://*.live.test",
            DATABASE_URL="postgres://nobody@127.0.0.1:1/none", **extra,
        )
        return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)

    def test_build_and_live_use_the_same_static_files(self):
        code = "from karobapaar import settings as s; print(s.STORAGES['staticfiles']['BACKEND'])"
        build, live = self.run_live(code, KAROBAPAAR_BUILD="1"), self.run_live(code)
        self.assertIn("Manifest", live.stdout, live.stderr)
        self.assertEqual(build.stdout, live.stdout)

    def test_a_crash_is_not_hidden_behind_a_fake_sign_in_page(self):
        code = (
            "from karobapaar import wsgi\n"
            "def broken(*a): raise ValueError('boom')\n"
            "wsgi._django_app = broken\n"
            "wsgi.application({'PATH_INFO': '/login/', 'REQUEST_METHOD': 'GET'}, print)\n"
        )
        result = self.run_live(code)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("boom", result.stderr)
        self.assertNotIn("200 OK", result.stdout)
