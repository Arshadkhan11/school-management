"""Support audit-events includes SchoolAuditEvent; deactivated session/token die."""

import secrets
from datetime import timedelta

from django.test import Client
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from karobapaar.platform.models import ApiToken, PlatformAuditEvent
from karobapaar.platform.services import create_api_token
from school.models import SchoolAuditEvent, User
from school.people_services import reset_school_user_password, set_school_user_active
from school.tenancy import tenant_context
from school.tests.test_phase1 import PASSWORD, make_teacher, make_user, open_school
from school.tests.test_phase2b import PhaseCase, confirm_otp, platform_user


class SupportSchoolAuditSearchTests(PhaseCase):
    def setUp(self):
        super().setUp()
        self.support, self.device = platform_user("supaudit", User.Role.PLATFORM_SUPPORT)
        self.panel = Client(HTTP_HOST="admin.localhost")
        self.panel.force_login(self.support)
        confirm_otp(self.panel, self.device)
        self.support.is_verified = lambda: True
        _token, self.raw = create_api_token(actor=self.support, name="Support audit")
        self.api = APIClient(HTTP_HOST="admin.localhost")
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {self.raw}")
        self.teacher = make_teacher(self.school, "Audit Teacher", "at@x.test", "T-AU")

    def _get(self, **params):
        return self.api.get("/api/support/v1/audit-events/", params)

    def test_finds_reset_and_deactivate_school_audit_events(self):
        with tenant_context(self.school):
            reset_school_user_password(
                actor=self.admin, school=self.school, user=self.teacher.user
            )
            set_school_user_active(
                actor=self.admin,
                school=self.school,
                user=self.teacher.user,
                active=False,
            )
        before = PlatformAuditEvent.objects.filter(action="support.audit_search").count()
        response = self._get(school="sunrise", source="school")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            PlatformAuditEvent.objects.filter(action="support.audit_search").count(),
            before + 1,
        )
        events = response.json()["events"]
        self.assertTrue(all(row["source"] == "school" for row in events))
        actions = {row["action"] for row in events}
        self.assertIn(SchoolAuditEvent.Action.USER_RESET, actions)
        self.assertIn(SchoolAuditEvent.Action.USER_DEACTIVATE, actions)
        for row in events:
            for key in row:
                self.assertFalse(str(key).lower().endswith("password"))
            self.assertNotIn("temporary_password", str(row))
            if isinstance(row.get("new_value"), dict):
                self.assertNotIn("password", row["new_value"])
            if isinstance(row.get("old_value"), dict):
                self.assertNotIn("password", row["old_value"])

    def test_school_a_never_sees_school_b_school_audit(self):
        other = open_school(name="Harbor School", slug="harbor")
        with tenant_context(other):
            other_admin = make_user(other, "Harbor Admin", "ha@h.test", User.Role.ADMIN)
            other_teacher = make_teacher(other, "Harbor T", "ht@h.test", "T-H")
            reset_school_user_password(
                actor=other_admin, school=other, user=other_teacher.user
            )
        response = self._get(school="sunrise", source="school", action="user_reset")
        self.assertEqual(response.status_code, 200)
        notes = " ".join(row.get("note") or "" for row in response.json()["events"])
        self.assertNotIn(other_teacher.user.username, notes)
        # Harbor search sees its own reset.
        harbor = self._get(school="harbor", source="school", action="user_reset")
        self.assertEqual(harbor.status_code, 200)
        self.assertTrue(
            any(
                other_teacher.user.username in (row.get("note") or "")
                for row in harbor.json()["events"]
            )
        )

    def test_no_password_fields_even_if_stored_in_json(self):
        with tenant_context(self.school):
            SchoolAuditEvent.objects.create(
                school=self.school,
                actor=self.admin,
                action=SchoolAuditEvent.Action.USER_RESET,
                note="poisoned row",
                new_value={
                    "username": "Tx",
                    "password": "should-not-leak",
                    "temporary_password": "also-secret",
                },
            )
        response = self._get(school="sunrise", source="school", action="user_reset")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertNotIn("should-not-leak", body)
        self.assertNotIn("also-secret", body)
        for row in response.json()["events"]:
            if row.get("note") == "poisoned row":
                self.assertNotIn("password", row.get("new_value") or {})
                self.assertNotIn("temporary_password", row.get("new_value") or {})

    def test_workflow_rows_still_tagged_and_item_filter_skips_school(self):
        from workflow.services import create_item

        item = create_item(
            actor=self.admin,
            owner=self.admin,
            school=self.school,
            kind="marks",
            title="Tagged",
        )
        with tenant_context(self.school):
            reset_school_user_password(
                actor=self.admin, school=self.school, user=self.teacher.user
            )
        both = self._get(school="sunrise")
        sources = {row["source"] for row in both.json()["events"]}
        self.assertIn("workflow", sources)
        self.assertIn("school", sources)
        by_item = self._get(school="sunrise", item=item.pk)
        self.assertTrue(all(row["source"] == "workflow" for row in by_item.json()["events"]))
        self.assertTrue(all(row["item_id"] == item.pk for row in by_item.json()["events"]))


class DeactivatedSessionAndTokenTests(PhaseCase):
    """Remember-me session cookie and any API token stop working after deactivate."""

    def test_remember_me_session_cookie_stops_after_deactivate(self):
        teacher = make_teacher(self.school, "Remember Me", "rm@x.test", "T-RM")
        client = Client(HTTP_HOST="sunrise.localhost")
        client.force_login(teacher.user)
        # Long-lived session (same path as school “remember me” expiry in signals).
        session = client.session
        session.set_expiry(60 * 60 * 24 * 14)
        session.save()
        self.assertEqual(client.get(reverse("home")).status_code, 200)

        set_school_user_active(
            actor=self.admin, school=self.school, user=teacher.user, active=False
        )
        response = client.get(reverse("home"))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse("login")))

        # Cookie alone must not re-auth: new client with same session key still fails.
        sid = client.cookies.get("sessionid")
        self.assertIsNotNone(sid)
        other = Client(HTTP_HOST="sunrise.localhost")
        other.cookies["sessionid"] = sid.value
        again = other.get(reverse("home"))
        self.assertIn(again.status_code, (302, 403))
        if again.status_code == 302:
            self.assertTrue(again.url.startswith(reverse("login")))

    def test_api_token_for_deactivated_user_is_rejected(self):
        teacher = make_teacher(self.school, "Token User", "tu@x.test", "T-TU")
        raw = secrets.token_urlsafe(32)
        # School users are not issued tokens in production; if a row exists, auth must still refuse.
        ApiToken.objects.create(
            user=teacher.user,
            name="stray",
            token_hash=ApiToken.hash_raw(raw),
            expires_at=timezone.now() + timedelta(days=30),
        )
        api = APIClient(HTTP_HOST="admin.localhost")
        api.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        # Active school user is already refused (platform-only).
        denied_active = api.get("/api/support/v1/sections/", {"school": "sunrise"})
        self.assertEqual(denied_active.status_code, 401)

        set_school_user_active(
            actor=self.admin, school=self.school, user=teacher.user, active=False
        )
        denied_inactive = api.get("/api/support/v1/sections/", {"school": "sunrise"})
        self.assertEqual(denied_inactive.status_code, 401)

        # Platform token also dies when that platform user is deactivated.
        support, device = platform_user("tokendeact", User.Role.PLATFORM_SUPPORT)
        panel = Client(HTTP_HOST="admin.localhost")
        panel.force_login(support)
        confirm_otp(panel, device)
        support.is_verified = lambda: True
        _tok, plat_raw = create_api_token(actor=support, name="Will deactivate")
        plat = APIClient(HTTP_HOST="admin.localhost")
        plat.credentials(HTTP_AUTHORIZATION=f"Bearer {plat_raw}")
        self.assertEqual(
            plat.get("/api/support/v1/sections/", {"school": "sunrise"}).status_code,
            200,
        )
        support.is_active = False
        support.save(update_fields=["is_active"])
        self.assertEqual(
            plat.get("/api/support/v1/sections/", {"school": "sunrise"}).status_code,
            401,
        )
