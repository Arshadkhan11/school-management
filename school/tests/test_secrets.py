"""Secrets and demo-credential guards."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from school.seed import assert_seed_allowed
from school.tests.test_phase1 import PASSWORD, open_school
from school.tenancy import tenant_context

ROOT = Path(__file__).resolve().parents[2]


def _import_settings_code():
    return (
        "import os, sys\n"
        "from unittest.mock import patch\n"
        "with patch('dotenv.load_dotenv', lambda *a, **k: False):\n"
        "    sys.modules.pop('karobapaar.settings', None)\n"
        "    import karobapaar.settings as s\n"
        "    print('ALLOWED_HOSTS=' + ','.join(s.ALLOWED_HOSTS))\n"
        "    print('BASE_DOMAIN=' + s.BASE_DOMAIN)\n"
        "    print('ENGINE=' + s.DATABASES['default']['ENGINE'])\n"
    )


class ProductionSecretKeyTests(SimpleTestCase):
    def test_app_refuses_to_start_in_production_without_secret_key(self):
        env = os.environ.copy()
        env.pop("DJANGO_SECRET_KEY", None)
        env["DJANGO_DEBUG"] = "0"
        env["ALLOWED_HOSTS"] = "example.com"
        env["BASE_DOMAIN"] = "example.com"
        env["DATABASE_URL"] = "sqlite:///:memory:"
        env["KAROBAPAAR_TESTING"] = "0"
        env["DJANGO_SETTINGS_MODULE"] = "karobapaar.settings"
        for key in ("VERCEL", "VERCEL_ENV", "VERCEL_URL", "VERCEL_PROJECT_PRODUCTION_URL"):
            env.pop(key, None)
        # Prevent dotenv from loading a local .env with a key.
        result = subprocess.run(
            [sys.executable, "-c", _import_settings_code()],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DJANGO_SECRET_KEY", result.stderr)

    def test_hosted_vercel_defaults_without_allowed_hosts_env(self):
        """Cursor/Vercel build imports settings with DEBUG off and no ALLOWED_HOSTS."""
        env = os.environ.copy()
        env["DJANGO_DEBUG"] = "0"
        env["DJANGO_SECRET_KEY"] = "hosted-test-secret-not-for-real-use-0123456789"
        env["KAROBAPAAR_TESTING"] = "0"
        env["DJANGO_SETTINGS_MODULE"] = "karobapaar.settings"
        env["VERCEL"] = "1"
        env["VERCEL_URL"] = "karo-bapaar.vercel.app"
        env["VERCEL_PROJECT_PRODUCTION_URL"] = "karo-bapaar.vercel.app"
        for key in ("ALLOWED_HOSTS", "BASE_DOMAIN", "DATABASE_URL"):
            env.pop(key, None)
        result = subprocess.run(
            [sys.executable, "-c", _import_settings_code()],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("karo-bapaar.vercel.app", result.stdout)
        self.assertIn(".vercel.app", result.stdout)
        self.assertIn("BASE_DOMAIN=karo-bapaar.vercel.app", result.stdout)
        self.assertIn("ENGINE=django.db.backends.sqlite3", result.stdout)

    def test_hosted_boots_without_django_secret_key(self):
        env = os.environ.copy()
        env["DJANGO_DEBUG"] = "0"
        env.pop("DJANGO_SECRET_KEY", None)
        env["KAROBAPAAR_TESTING"] = "0"
        env["DJANGO_SETTINGS_MODULE"] = "karobapaar.settings"
        env["VERCEL"] = "1"
        env["VERCEL_URL"] = "karo-bapaar.vercel.app"
        env["VERCEL_PROJECT_PRODUCTION_URL"] = "karo-bapaar.vercel.app"
        for key in ("ALLOWED_HOSTS", "BASE_DOMAIN", "DATABASE_URL"):
            env.pop(key, None)
        result = subprocess.run(
            [sys.executable, "-c", _import_settings_code()],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_hosted_without_vercel_url_does_not_use_bare_vercel_app_base(self):
        env = os.environ.copy()
        env["DJANGO_DEBUG"] = "0"
        env["DJANGO_SECRET_KEY"] = "hosted-test-secret-not-for-real-use-0123456789"
        env["KAROBAPAAR_TESTING"] = "0"
        env["DJANGO_SETTINGS_MODULE"] = "karobapaar.settings"
        env["VERCEL"] = "1"
        for key in (
            "ALLOWED_HOSTS",
            "BASE_DOMAIN",
            "DATABASE_URL",
            "VERCEL_URL",
            "VERCEL_BRANCH_URL",
            "VERCEL_PROJECT_PRODUCTION_URL",
        ):
            env.pop(key, None)
        result = subprocess.run(
            [sys.executable, "-c", _import_settings_code()],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("BASE_DOMAIN=karo-bapaar.apps.grok.bot", result.stdout)
        self.assertNotIn("BASE_DOMAIN=vercel.app", result.stdout)

    def test_cursor_host_without_vercel_env_still_boots(self):
        """Platform may inject DB/secret without VERCEL* or ALLOWED_HOSTS."""
        env = os.environ.copy()
        env["DJANGO_DEBUG"] = "0"
        env["DJANGO_SECRET_KEY"] = "hosted-test-secret-not-for-real-use-0123456789"
        env["DATABASE_URL"] = "sqlite:///:memory:"
        env["KAROBAPAAR_TESTING"] = "0"
        env["DJANGO_SETTINGS_MODULE"] = "karobapaar.settings"
        for key in (
            "ALLOWED_HOSTS",
            "BASE_DOMAIN",
            "VERCEL",
            "VERCEL_ENV",
            "VERCEL_URL",
            "VERCEL_BRANCH_URL",
            "VERCEL_PROJECT_PRODUCTION_URL",
            "AWS_LAMBDA_FUNCTION_NAME",
            "CURSOR_APP",
        ):
            env.pop(key, None)
        result = subprocess.run(
            [sys.executable, "-c", _import_settings_code()],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("BASE_DOMAIN=karo-bapaar.apps.grok.bot", result.stdout)

    def test_hosted_uses_platform_database_url_when_present(self):
        env = os.environ.copy()
        env["DJANGO_DEBUG"] = "0"
        env["DJANGO_SECRET_KEY"] = "hosted-test-secret-not-for-real-use-0123456789"
        env["KAROBAPAAR_TESTING"] = "0"
        env["DJANGO_SETTINGS_MODULE"] = "karobapaar.settings"
        env["VERCEL"] = "1"
        env["VERCEL_URL"] = "karo-bapaar.vercel.app"
        env["DATABASE_URL"] = "postgres://user:pass@db.example:5432/karobapaar"
        env.pop("ALLOWED_HOSTS", None)
        env.pop("BASE_DOMAIN", None)
        result = subprocess.run(
            [sys.executable, "-c", _import_settings_code()],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ENGINE=django.db.backends.postgresql", result.stdout)


class SignInCredentialTests(TestCase):
    def setUp(self):
        self.school = open_school()
        self._tenant = tenant_context(self.school)
        self._tenant.__enter__()
        self.addCleanup(self._tenant.__exit__, None, None, None)
        self.client.defaults["HTTP_HOST"] = "sample.localhost"

    @override_settings(DEBUG=False, SHOW_DEMO_LOGINS=False)
    def test_sign_in_page_contains_no_demo_credentials_when_debug_is_off(self):
        response = self.client.get(reverse("login"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertNotIn("A184220", body)
        self.assertNotIn("Sample school logins", body)
        self.assertNotIn(PASSWORD, body)
        self.assertNotIn("".join(("Demo-", "school-", "2026")), body)

    @override_settings(DEBUG=True, SHOW_DEMO_LOGINS=True)
    def test_debug_helper_shows_usernames_never_passwords(self):
        response = self.client.get(reverse("login"))
        self.assertContains(response, "A184220")
        self.assertContains(response, "printed once")
        self.assertNotContains(response, PASSWORD)
        self.assertNotIn("".join(("Demo-", "school-", "2026")), response.content.decode())


class SeedGuardTests(SimpleTestCase):
    @override_settings(DEBUG=False, RUNNING_TESTS=False)
    def test_seed_demo_refuses_in_production_mode(self):
        with patch.dict(os.environ, {"ALLOW_DEMO_SEED": "0"}, clear=False):
            with self.assertRaises(ImproperlyConfigured):
                assert_seed_allowed(allow_production=False)
            with self.assertRaises(ImproperlyConfigured):
                assert_seed_allowed(allow_production=True)

    @override_settings(DEBUG=False, RUNNING_TESTS=False)
    def test_seed_demo_allows_with_flag_and_env(self):
        with patch.dict(os.environ, {"ALLOW_DEMO_SEED": "1"}, clear=False):
            assert_seed_allowed(allow_production=True)

    @override_settings(DEBUG=True)
    def test_seed_demo_allows_when_debug_is_on(self):
        assert_seed_allowed(allow_production=False)
