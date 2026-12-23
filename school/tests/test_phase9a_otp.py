"""Phase 9a: school-admin TOTP enrolment, axes lockout, recovery, platform reset."""

from __future__ import annotations

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django_otp.oath import TOTP
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from karobapaar.platform.models import PlatformAuditEvent
from karobapaar.platform.services import create_api_token, reset_otp
from school.models import SchoolSettings, SecurityEvent, User
from school.otp import install_demo_totp
from school.tenancy import tenant_context
from school.tests.test_phase1 import PASSWORD, make_user, open_school
from school.tests.test_phase2b import confirm_otp, platform_user


@override_settings(REQUIRE_OTP=True, SCHOOL_ADMIN_OTP_REQUIRED=True, SKIP_SCHOOL_ADMIN_OTP=False)
class SchoolAdminOtpRequiredTests(TestCase):
    def setUp(self):
        self.school = open_school("Sunrise Public School", "sunrise")
        self._ctx = tenant_context(self.school)
        self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        SchoolSettings.objects.get_or_create(school=self.school)
        self.admin = make_user(
            self.school, "Aditi Sharma", "aditi@sunrise.test", User.Role.ADMIN, "A184220"
        )
        self.coord = make_user(
            self.school, "Neha Kapoor", "neha@sunrise.test", User.Role.COORDINATOR, "C552001"
        )
        self.teacher = make_user(
            self.school, "Ananya", "t@sunrise.test", User.Role.TEACHER, "T184220"
        )
        self.parent = make_user(
            self.school, "Meera", "p@sunrise.test", User.Role.PARENT, "P184220"
        )
        self.client = Client(HTTP_HOST="sunrise.localhost")

    def test_admin_not_enrolled_is_blocked(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("home"))
        self.assertRedirects(response, reverse("school_otp_enroll"))
        enroll = self.client.get(reverse("school_otp_enroll"))
        self.assertEqual(enroll.status_code, 200)
        self.assertContains(enroll, "Manual key")

    def test_enrol_then_verify_with_totp(self):
        self.client.force_login(self.admin)
        self.client.get(reverse("school_otp_enroll"))
        device = TOTPDevice.objects.get(user=self.admin, confirmed=False)
        code = f"{TOTP(device.bin_key).token():06d}"
        done = self.client.post(reverse("school_otp_enroll"), {"token": code})
        self.assertEqual(done.status_code, 200)
        self.assertContains(done, "Recovery codes")
        self.assertEqual(StaticToken.objects.filter(device__user=self.admin).count(), 10)
        # Session is verified after enrol confirm.
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)

    def test_wrong_code_locks_via_axes(self):
        from axes.models import AccessAttempt

        AccessAttempt.objects.all().delete()
        install_demo_totp(self.admin)
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.get(reverse("home")), reverse("school_otp"))
        statuses = []
        for _ in range(6):
            bad = self.client.post(reverse("school_otp"), {"token": "000000"})
            statuses.append(bad.status_code)
        # Axes middleware answers 429 once the failure limit is reached.
        self.assertIn(429, statuses, statuses)
        self.assertTrue(AccessAttempt.objects.exists())

    def test_recovery_code_works_once(self):
        _device, codes, _token = install_demo_totp(self.admin)
        self.client.force_login(self.admin)
        first = codes[0]
        ok = self.client.post(reverse("school_otp"), {"token": first})
        self.assertRedirects(ok, reverse("home"))
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)
        # New browser session must re-verify; same recovery code is spent.
        other = Client(HTTP_HOST="sunrise.localhost")
        other.force_login(self.admin)
        reuse = other.post(reverse("school_otp"), {"token": first})
        self.assertEqual(reuse.status_code, 200)
        self.assertContains(reuse, "That code is not right")

    def test_teachers_and_parents_unaffected(self):
        for person in (self.teacher, self.parent):
            client = Client(HTTP_HOST="sunrise.localhost")
            client.force_login(person)
            self.assertEqual(client.get(reverse("home")).status_code, 200)
            self.assertEqual(client.get(reverse("school_otp_enroll")).status_code, 403)

    def test_coordinator_optional_until_enrolled(self):
        self.client.force_login(self.coord)
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)
        # May enrol voluntarily.
        enroll = self.client.get(reverse("school_otp_enroll"))
        self.assertEqual(enroll.status_code, 200)
        self.assertContains(enroll, "optional")


@override_settings(REQUIRE_OTP=True, SCHOOL_ADMIN_OTP_REQUIRED=True, SKIP_SCHOOL_ADMIN_OTP=False)
class SchoolAdminOtpResetTests(TestCase):
    def setUp(self):
        self.school = open_school("Sunrise Public School", "sunrise")
        self.other = open_school("Lakeview Academy", "lakeview")
        self._ctx = tenant_context(self.school)
        self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        SchoolSettings.objects.get_or_create(school=self.school)
        with tenant_context(self.other):
            SchoolSettings.objects.get_or_create(school=self.other)
        self.admin = make_user(
            self.school, "Aditi", "aditi@sunrise.test", User.Role.ADMIN, "A184220"
        )
        self.peer = make_user(
            self.school, "Peer Admin", "peer@sunrise.test", User.Role.ADMIN, "A184221"
        )
        install_demo_totp(self.admin)
        install_demo_totp(self.peer)
        self.support, self.device = platform_user("support", User.Role.PLATFORM_SUPPORT)
        self.panel = Client(HTTP_HOST="admin.localhost")
        self.panel.force_login(self.support)
        confirm_otp(self.panel, self.device)

    def test_platform_reset_is_audited(self):
        before = PlatformAuditEvent.objects.filter(action="otp_reset").count()
        sec_before = SecurityEvent.unscoped.filter(action=SecurityEvent.Action.OTP_RESET).count()
        response = self.panel.post(reverse("platform_otp_reset", args=[self.admin.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(PlatformAuditEvent.objects.filter(action="otp_reset").count(), before + 1)
        self.assertEqual(
            SecurityEvent.unscoped.filter(action=SecurityEvent.Action.OTP_RESET).count(),
            sec_before + 1,
        )
        self.assertFalse(TOTPDevice.objects.filter(user=self.admin).exists())
        # Admin must enrol again.
        school = Client(HTTP_HOST="sunrise.localhost")
        school.force_login(self.admin)
        self.assertRedirects(school.get(reverse("home")), reverse("school_otp_enroll"))

    def test_school_admin_cannot_reset_peer_totp(self):
        from django.core.exceptions import PermissionDenied

        with self.assertRaises(PermissionDenied):
            reset_otp(
                actor=self.admin,
                user=self.peer,
                source=PlatformAuditEvent.Source.PANEL,
            )
        self.assertTrue(TOTPDevice.objects.filter(user=self.peer, confirmed=True).exists())

    def test_reset_is_tenant_scoped_in_audit(self):
        reset_otp(
            actor=self.support,
            user=self.admin,
            source=PlatformAuditEvent.Source.PANEL,
        )
        event = PlatformAuditEvent.objects.filter(action="otp_reset").latest("pk")
        self.assertEqual(event.school_id, self.school.pk)
        self.assertNotEqual(event.school_id, self.other.pk)


@override_settings(SCHOOL_ADMIN_OTP_REQUIRED=False, SKIP_SCHOOL_ADMIN_OTP=True, DEBUG=True)
class DemoSkipSettingTests(TestCase):
    def test_skip_setting_allows_admin_without_device_when_debug(self):
        school = open_school("Sunrise Public School", "sunrise")
        ctx = tenant_context(school)
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        SchoolSettings.objects.get_or_create(school=school)
        admin = make_user(school, "Aditi", "a@sunrise.test", User.Role.ADMIN, "A184220")
        client = Client(HTTP_HOST="sunrise.localhost")
        client.force_login(admin)
        self.assertEqual(client.get(reverse("home")).status_code, 200)


@override_settings(REQUIRE_OTP=False, SCHOOL_ADMIN_OTP_REQUIRED=False)
class PasswordOnlySignInTests(TestCase):
    """The default: nobody is asked for a code, even if they enrolled a device earlier."""

    def test_platform_staff_sign_in_and_create_a_token_with_a_password(self):
        for number, role in enumerate((User.Role.PLATFORM_SUPERUSER, User.Role.PLATFORM_SUPPORT)):
            user, _device = platform_user(f"plain{number}", role)
            client = Client(HTTP_HOST="admin.localhost")
            client.post(reverse("login"), {"username": user.username, "password": PASSWORD})
            self.assertEqual(client.get(reverse("platform_schools")).status_code, 200)
            _token, raw = create_api_token(actor=user, name="Laptop")
            self.assertTrue(raw)

    def test_wrong_password_is_still_refused(self):
        platform_user("plain9", User.Role.PLATFORM_SUPERUSER)
        client = Client(HTTP_HOST="admin.localhost")
        client.post(reverse("login"), {"username": "plain9", "password": "wrong"})
        self.assertEqual(client.get(reverse("platform_schools")).status_code, 302)
