"""Phase 5b: request id middleware and read-only support API."""

import logging
from datetime import date, time
from io import StringIO

from django.test import Client, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from karobapaar.platform.models import ApiToken, PlatformAuditEvent
from karobapaar.platform.services import create_api_token
from school.logging_utils import JsonFormatter, RequestContextFilter, current_request_id, scrub_value
from school.models import AttendanceMark, Period, SchoolSettings, Section, Subject, TeacherSubject, User
from school.tenancy import tenant_context
from school.tests.test_phase1 import PASSWORD, make_section, make_student, make_teacher, make_user, open_school
from school.tests.test_phase2b import PhaseCase, confirm_otp, platform_user
from school.timetable import ensure_timetable_draft, save_timetable_slots
from workflow.models import AuditEvent, WorkItem
from workflow.services import approve, create_item, submit


class RequestIdMiddlewareTests(PhaseCase):
    def test_accepts_and_echoes_request_id_on_every_response(self):
        response = self.client.get(reverse("home"), HTTP_X_REQUEST_ID="abc123def")
        self.assertEqual(response["X-Request-ID"], "abc123def")

    def test_mints_request_id_when_missing(self):
        response = self.client.get(reverse("home"))
        self.assertTrue(response["X-Request-ID"])
        self.assertGreaterEqual(len(response["X-Request-ID"]), 16)

    def test_logs_include_request_id_and_scrub_secrets(self):
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(JsonFormatter())
        handler.addFilter(RequestContextFilter())
        logger = logging.getLogger("karobapaar.request")
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        try:
            self.client.get(reverse("home"), HTTP_X_REQUEST_ID="logcheck99")
        finally:
            logger.removeHandler(handler)
        text = stream.getvalue()
        self.assertIn("logcheck99", text)
        self.assertNotIn("password", text.lower().split("msg")[0] if False else text)
        scrubbed = scrub_value({"password": "secret", "Authorization": "Bearer abc", "cookie": "x"})
        self.assertEqual(scrubbed["password"], "[redacted]")
        self.assertEqual(scrubbed["Authorization"], "[redacted]")
        self.assertEqual(scrubbed["cookie"], "[redacted]")


class SupportApiTests(PhaseCase):
    def setUp(self):
        super().setUp()
        self.support, self.device = platform_user("support", User.Role.PLATFORM_SUPPORT)
        self.panel = Client(HTTP_HOST="admin.localhost")
        self.panel.force_login(self.support)
        confirm_otp(self.panel, self.device)
        self.support.is_verified = lambda: True
        _token, self.raw = create_api_token(actor=self.support, name="Support laptop")
        self.api = APIClient(HTTP_HOST="admin.localhost")
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {self.raw}")
        self.section = make_section(self.school, "6", "A")
        make_student(self.school, self.section, "Aisha", "ADM-1")

    def _get(self, path, **params):
        return self.api.get(path, params, HTTP_X_REQUEST_ID="sup-test-1")

    def test_tech_token_works_and_writes_audit(self):
        before = PlatformAuditEvent.objects.count()
        response = self._get("/api/support/v1/users/", school="sunrise", q="A184220")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Request-ID"], "sup-test-1")
        self.assertEqual(response.json()["school"], "sunrise")
        self.assertTrue(response.json()["results"])
        self.assertEqual(PlatformAuditEvent.objects.count(), before + 1)
        event = PlatformAuditEvent.objects.order_by("-pk").first()
        self.assertEqual(event.action, "support.user_lookup")
        self.assertEqual(event.school_id, self.school.pk)
        self.assertEqual(event.actor_id, self.support.pk)

    def test_school_staff_token_is_refused(self):
        # School users cannot hold usable platform API tokens; force a forged hash path
        # by authenticating as school admin via session — still refused by IsPlatformUser.
        school_api = APIClient(HTTP_HOST="admin.localhost")
        school_api.force_authenticate(user=self.admin)
        response = school_api.get("/api/support/v1/users/", {"school": "sunrise", "q": "A184220"})
        self.assertIn(response.status_code, (401, 403))
        body = response.json()
        self.assertIn(body.get("code"), ("unauthorized", "forbidden", "error"))
        self.assertIn("request_id", body)

        # Raw bearer that is not a platform token.
        bad = APIClient(HTTP_HOST="admin.localhost")
        bad.credentials(HTTP_AUTHORIZATION="Bearer not-a-real-token")
        denied = bad.get("/api/support/v1/sections/", {"school": "sunrise"})
        self.assertEqual(denied.status_code, 401)
        self.assertEqual(denied.json()["code"], "unauthorized")

    def test_school_a_data_never_appears_for_school_b(self):
        with tenant_context(self.other):
            other_admin = make_user(
                self.other, "Kiran", "kiran@lakeview.test", User.Role.ADMIN, "A999999"
            )
            other_section = make_section(self.other, "6", "A")
            make_student(self.other, other_section, "Hidden", "LA-1")

        # Asking for lakeview must not return sunrise usernames.
        response = self._get("/api/support/v1/users/", school="lakeview", q="A184220")
        self.assertEqual(response.status_code, 200)
        usernames = [r.get("username") for r in response.json()["results"] if r.get("kind") == "user"]
        self.assertNotIn(self.admin.username, usernames)

        # Sunrise section id is not found under lakeview.
        missing = self._get(
            f"/api/support/v1/sections/{self.section.pk}/",
            school="lakeview",
        )
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["code"], "not_found")

    def test_write_methods_refused(self):
        response = self.api.post(
            "/api/support/v1/users/?school=sunrise&q=A184220",
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.json()["code"], "method_not_allowed")
        self.assertIn("request_id", response.json())

    def test_every_endpoint_writes_audit_and_is_school_scoped(self):
        item = create_item(
            actor=self.admin,
            owner=self.admin,
            school=self.school,
            kind=WorkItem.Kind.ATTENDANCE,
            title="Register",
            section=self.section,
            day=date(2026, 11, 26),
        )
        for student in self.section.students.all():
            AttendanceMark.objects.create(
                school=self.school,
                work_item=item,
                student=student,
                status=AttendanceMark.Status.PRESENT,
            )
        submit(item, self.admin)
        before = PlatformAuditEvent.objects.filter(action__startswith="support.").count()

        calls = [
            ("/api/support/v1/users/", {"school": "sunrise", "q": "ADM-1"}),
            ("/api/support/v1/sections/", {"school": "sunrise"}),
            (f"/api/support/v1/sections/{self.section.pk}/", {"school": "sunrise"}),
            (
                "/api/support/v1/attendance/",
                {"school": "sunrise", "date": "2026-11-26", "section": self.section.pk},
            ),
            (
                "/api/support/v1/timetable/",
                {"school": "sunrise", "section": self.section.pk},
            ),
            (f"/api/support/v1/workflow/{item.pk}/", {"school": "sunrise"}),
            ("/api/support/v1/audit-events/", {"school": "sunrise", "item": item.pk}),
        ]
        for path, params in calls:
            with self.subTest(path=path):
                response = self._get(path, **params)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()["school"], "sunrise")

        after = PlatformAuditEvent.objects.filter(action__startswith="support.").count()
        self.assertEqual(after, before + len(calls))
        # Workflow audit search returns school events only.
        audit = self._get("/api/support/v1/audit-events/", school="sunrise", item=item.pk)
        ids = {row["item_id"] for row in audit.json()["events"]}
        self.assertIn(item.pk, ids)

    def test_missing_school_param_is_plain_error(self):
        response = self.api.get("/api/support/v1/sections/")
        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertEqual(body["code"], "school_required")
        self.assertIn("request_id", body)
        self.assertNotIn("traceback", body)
        self.assertNotIn("Traceback", str(body))

    def test_logs_for_support_call_carry_request_id_without_token(self):
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(JsonFormatter())
        handler.addFilter(RequestContextFilter())
        logger = logging.getLogger("karobapaar.request")
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        try:
            self.api.get(
                "/api/support/v1/sections/",
                {"school": "sunrise"},
                HTTP_X_REQUEST_ID="secret-safe-77",
                HTTP_AUTHORIZATION=f"Bearer {self.raw}",
            )
        finally:
            logger.removeHandler(handler)
        text = stream.getvalue()
        self.assertIn("secret-safe-77", text)
        self.assertNotIn(self.raw, text)
        self.assertNotIn("Bearer ", text)


class SupportTimetableApiTests(PhaseCase):
    """Support timetable uses real Period / Subject / TeacherSubject / TimetableSlot."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.support, self.device = platform_user("support2", User.Role.PLATFORM_SUPPORT)
        self.panel = Client(HTTP_HOST="admin.localhost")
        self.panel.force_login(self.support)
        confirm_otp(self.panel, self.device)
        self.support.is_verified = lambda: True
        _token, self.raw = create_api_token(actor=self.support, name="Support TT")
        self.api = APIClient(HTTP_HOST="admin.localhost")
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {self.raw}")
        self.coordinator = make_user(
            self.school, "Neha", "neha@sunrise.test", User.Role.COORDINATOR, "C100001"
        )
        self.teacher = make_teacher(self.school, "Rao", "rao@sunrise.test", "T-RAO")
        self.section = make_section(self.school, "7", "A", self.teacher)
        self.period = Period.objects.create(
            school=self.school,
            number=1,
            name="Period 1",
            start_time=time(9, 0),
            end_time=time(9, 45),
        )
        self.subject = Subject.objects.create(school=self.school, name="Mathematics", code="MATH")
        TeacherSubject.objects.create(
            school=self.school, teacher=self.teacher, subject=self.subject
        )

    def _publish_live(self):
        draft = ensure_timetable_draft(self.admin, self.section)
        save_timetable_slots(
            draft,
            self.admin,
            [
                {
                    "weekday": 0,
                    "period": self.period,
                    "subject": self.subject,
                    "teacher": self.teacher,
                }
            ],
        )
        submit(draft, self.admin)
        return approve(draft, self.coordinator)

    def test_returns_live_timetable_for_section(self):
        live = self._publish_live()
        response = self.api.get(
            "/api/support/v1/timetable/",
            {"school": "sunrise", "section": self.section.pk},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["school"], "sunrise")
        self.assertEqual(body["live"]["work_item_id"], live.pk)
        self.assertEqual(body["live"]["state"], "published")
        self.assertEqual(len(body["live"]["slots"]), 1)
        slot = body["live"]["slots"][0]
        self.assertEqual(slot["subject"]["code"], "MATH")
        self.assertEqual(slot["period"]["name"], "Period 1")
        self.assertEqual(slot["teacher"]["username"], self.teacher.user.username)
        self.assertTrue(any(p["name"] == "Period 1" for p in body["periods"]))
        self.assertTrue(any(s["code"] == "MATH" for s in body["subjects"]))
        self.assertTrue(any(t["subject_code"] == "MATH" for t in body["teacher_subjects"]))
        self.assertEqual(body["pending"], [])

    def test_pending_revisions_only_when_asked(self):
        self._publish_live()
        draft = ensure_timetable_draft(self.admin, self.section, reason="Swap Monday")
        submit(draft, self.admin)
        hidden = self.api.get(
            "/api/support/v1/timetable/",
            {"school": "sunrise", "section": self.section.pk},
        )
        self.assertEqual(hidden.status_code, 200)
        self.assertEqual(hidden.json()["pending"], [])
        shown = self.api.get(
            "/api/support/v1/timetable/",
            {
                "school": "sunrise",
                "section": self.section.pk,
                "include_pending": "1",
            },
        )
        self.assertEqual(shown.status_code, 200)
        pending = shown.json()["pending"]
        self.assertTrue(pending)
        self.assertEqual(pending[0]["state"], "submitted")
        self.assertIn("slots", pending[0])

    def test_school_a_never_sees_school_b_timetable(self):
        self._publish_live()
        with tenant_context(self.other):
            SchoolSettings.objects.get_or_create(school=self.other)
            other_admin = make_user(
                self.other, "Kiran", "kiran@lakeview.test", User.Role.ADMIN, "A888888"
            )
            other_coord = make_user(
                self.other, "OC", "oc@lakeview.test", User.Role.COORDINATOR, "C888888"
            )
            other_teacher = make_teacher(self.other, "Other", "ot@lakeview.test", "T-O")
            other_section = make_section(self.other, "7", "A", other_teacher)
            other_period = Period.objects.create(
                school=self.other,
                number=1,
                name="Period 1",
                start_time=time(9, 0),
                end_time=time(9, 45),
            )
            other_subject = Subject.objects.create(
                school=self.other, name="English", code="ENG"
            )
            draft = ensure_timetable_draft(other_admin, other_section)
            save_timetable_slots(
                draft,
                other_admin,
                [
                    {
                        "weekday": 0,
                        "period": other_period,
                        "subject": other_subject,
                        "teacher": other_teacher,
                    }
                ],
            )
            submit(draft, other_admin)
            approve(draft, other_coord)

        # Sunrise section id is invisible under lakeview.
        missing = self.api.get(
            "/api/support/v1/timetable/",
            {"school": "lakeview", "section": self.section.pk},
        )
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["code"], "not_found")

        # Lakeview response must not mention sunrise teacher username or MATH from school A.
        with tenant_context(self.other):
            lake_section = Section.objects.get(school=self.other, grade="7", name="A")
            lake_section_id = lake_section.pk
        lake = self.api.get(
            "/api/support/v1/timetable/",
            {"school": "lakeview", "section": lake_section_id},
        )
        self.assertEqual(lake.status_code, 200)
        body = lake.json()
        self.assertEqual(body["school"], "lakeview")
        self.assertEqual(body["live"]["slots"][0]["subject"]["code"], "ENG")
        codes = [s["code"] for s in body["subjects"]]
        self.assertNotIn("MATH", codes)
        self.assertNotIn(self.teacher.user.username, str(body))

    def test_timetable_lookup_writes_platform_audit_event(self):
        self._publish_live()
        before = PlatformAuditEvent.objects.filter(action="support.timetable_lookup").count()
        response = self.api.get(
            "/api/support/v1/timetable/",
            {"school": "sunrise", "section": self.section.pk},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            PlatformAuditEvent.objects.filter(action="support.timetable_lookup").count(),
            before + 1,
        )
        event = PlatformAuditEvent.objects.filter(action="support.timetable_lookup").latest("pk")
        self.assertEqual(event.school_id, self.school.pk)
        self.assertEqual(event.actor_id, self.support.pk)
        self.assertTrue(event.payload.get("live"))
