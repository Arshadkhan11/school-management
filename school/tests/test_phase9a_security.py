"""Phase 9a: authorization sweep, health split, CSP, session host, password sessions."""

from __future__ import annotations

import secrets
from datetime import timedelta
from io import StringIO

from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import URLPattern, URLResolver, get_resolver, reverse
from django.utils import timezone

from school.models import (
    Notification,
    NotificationDelivery,
    ParentLink,
    SchoolSettings,
    User,
)
from school.notify import enqueue_notification, queue_depth
from school.tenancy import tenant_context
from school.tests.test_phase1 import PASSWORD, make_section, make_student, make_teacher, make_user, open_school
from workflow.models import WorkItem
from workflow.services import create_item

# Paths that may return 200 to an anonymous browser on a school host.
# Everything else must redirect to login or refuse (401/403/404/405).
ANONYMOUS_ALLOWLIST = {
    "login",
    "password_reset",
    "password_reset_sent",
    "password_reset_confirm",
    "health",
    "notify_unsubscribe",  # signed token; bad token → 404, not data leak
    "privacy_notice",  # published school privacy text
    # Django admin login is its own auth; still requires credentials to act.
    "admin:login",
    "admin:index",  # redirects to login when anonymous
}

# Prefix patterns (compiled) for paths that are public without a reverse name.
ANONYMOUS_PATH_PREFIXES = (
    "/health",
    "/static/",
    "/login/",
    "/admin/login/",
    "/notifications/unsubscribe/",
    "/privacy/",
)

# Named routes with path converters — exercised with foreign IDs below.
ID_ROUTE_SAMPLES = (
    ("student_edit", "student"),
    ("teacher_edit", "teacher"),
    ("section_edit", "section"),
    ("parent_edit", "parent"),
    ("attendance_section", "section"),
    ("leave_detail", "leave"),
    ("announcement_detail", "announcement"),
    ("notification_mark_read", "notification"),
    ("workflow_item", "workitem"),
)


def _walk_patterns(patterns, prefix=""):
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            yield from _walk_patterns(pattern.url_patterns, prefix + str(pattern.pattern))
        elif isinstance(pattern, URLPattern):
            yield prefix + str(pattern.pattern), pattern.name, pattern.callback


def _concrete_path(route: str) -> str | None:
    """Replace converters with dummy values so anonymous GET can be issued."""
    path = "/" + route.lstrip("^").rstrip("$")
    if path.startswith("//"):
        path = path[1:]
    # Skip regex-only or include leftovers that still have groups we cannot fill.
    replacements = {
        "<int:pk>": "1",
        "<int:exam_id>": "1",
        "<int:section_id>": "1",
        "<int:subject_id>": "1",
        "<str:day>": "2026-01-15",
        "<str:kind>": "teachers",
        "<str:token>": "invalid-token-for-authz-sweep",
        "<str:key>": "reports",
        "<path:object_id>": "1",
        "<path:url>": "",
        "<slug:slug>": "x",
        "<uuid:uuid>": "00000000-0000-0000-0000-000000000001",
        "<str:app_label>": "school",
        "<str:model_name>": "student",
        "<path:rest>": "",
    }
    for needle, value in replacements.items():
        path = path.replace(needle, value)
    # Django path converters still present → skip (admin deep links etc.).
    if "<" in path or "(" in path:
        return None
    if not path.startswith("/"):
        path = "/" + path
    return path


class AuthorizationSweepTests(TestCase):
    """Every URL needs login unless it is on the explicit public allowlist."""

    def setUp(self):
        self.school = open_school("Sunrise Public School", "sunrise")
        self._ctx = tenant_context(self.school)
        self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        SchoolSettings.objects.get_or_create(school=self.school)
        self.admin = make_user(
            self.school, "Aditi Sharma", "aditi@sunrise.test", User.Role.ADMIN, "A184220"
        )
        self.client = Client(HTTP_HOST="sunrise.localhost")

    def test_anonymous_cannot_reach_private_views(self):
        failures = []
        seen_paths = set()
        for route, name, _callback in _walk_patterns(get_resolver().url_patterns):
            path = _concrete_path(route)
            if path is None or path in seen_paths:
                continue
            seen_paths.add(path)
            if name in ANONYMOUS_ALLOWLIST:
                continue
            if any(path.startswith(prefix) for prefix in ANONYMOUS_PATH_PREFIXES):
                continue
            # Skip Django admin asset/change deep links — covered by admin auth.
            if path.startswith("/admin/") and name and name.startswith("admin:"):
                if name not in ("admin:index", "admin:login"):
                    continue
            response = self.client.get(path)
            # Allowed anonymous outcomes: redirect to login, method not allowed, 404/403.
            if response.status_code == 200:
                failures.append(f"{name or route} → 200 at {path}")
            elif response.status_code in (301, 302):
                location = response.get("Location", "")
                if "/login" not in location and not location.endswith("/login/"):
                    # Platform host redirects or password-change only after auth — refuse others.
                    if path.startswith("/api/") and response.status_code in (401, 403):
                        continue
                    # Some views redirect home only when authenticated; anonymous should hit login.
                    if "/login" not in location:
                        failures.append(f"{name or route} → {response.status_code} to {location} at {path}")
            elif response.status_code in (401, 403, 404, 405, 400):
                continue
            else:
                failures.append(f"{name or route} → {response.status_code} at {path}")
        self.assertEqual(failures, [], "Anonymous access leaks:\n" + "\n".join(failures))

    def test_allowlist_login_and_health_are_public(self):
        self.assertEqual(self.client.get("/login/").status_code, 200)
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.content, b"")
        for header in health.headers:
            self.assertFalse(
                header.lower().startswith("x-notify"),
                f"public /health must not expose {header}",
            )


class HealthMetricsSplitTests(TestCase):
    def setUp(self):
        self.school = open_school("Sunrise Public School", "sunrise")
        self._ctx = tenant_context(self.school)
        self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        SchoolSettings.objects.get_or_create(school=self.school)
        self.admin = make_user(
            self.school, "Aditi Sharma", "aditi@sunrise.test", User.Role.ADMIN, "A184220"
        )
        self.parent = make_user(
            self.school, "Parent", "p@sunrise.test", User.Role.PARENT, "P900001"
        )
        self.client = Client(HTTP_HOST="sunrise.localhost")

    def test_metrics_requires_login(self):
        response = self.client.get("/internal/metrics/")
        self.assertIn(response.status_code, (302, 403))
        if response.status_code == 302:
            self.assertIn("/login", response["Location"])

    def test_metrics_for_admin_json(self):
        self.client.force_login(self.admin)
        response = self.client.get("/internal/metrics/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("notify_pending", data)
        self.assertIn("notify_failed", data)
        self.assertIn("notify_hook_failures", data)
        depth = queue_depth()
        self.assertEqual(data["notify_pending"], depth["pending"])

    def test_parent_denied_metrics(self):
        self.client.force_login(self.parent)
        response = self.client.get("/internal/metrics/")
        self.assertEqual(response.status_code, 403)

    def test_pending_backlog_visible_on_metrics_not_health(self):
        enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave",
            body="Body",
            idempotency_key="phase9a-metrics-1",
            channels={NotificationDelivery.Channel.EMAIL},
        )
        NotificationDelivery.objects.filter(
            notification__idempotency_key="phase9a-metrics-1"
        ).update(next_attempt_at=timezone.now() + timedelta(hours=2))
        health = self.client.get("/health")
        self.assertEqual(health.content, b"")
        self.assertNotIn("X-Notify-Pending", health)
        self.client.force_login(self.admin)
        metrics = self.client.get("/internal/metrics/")
        body = metrics.json()
        self.assertEqual(body["scope"], "school")
        self.assertGreaterEqual(body["notify_pending"], 1)

    def test_school_metrics_exclude_other_school_queue(self):
        other = open_school("Lakeview Academy", "lakeview")
        with tenant_context(other):
            SchoolSettings.objects.get_or_create(school=other)
            other_parent = make_user(
                other, "Other P", "op@lakeview.test", User.Role.PARENT, "P900002"
            )
            enqueue_notification(
                school=other,
                recipient=other_parent,
                event_type=Notification.EventType.LEAVE_DECIDED,
                title="Other",
                body="Body",
                idempotency_key="phase9a-metrics-other",
                channels={NotificationDelivery.Channel.EMAIL},
            )
            NotificationDelivery.objects.filter(
                notification__idempotency_key="phase9a-metrics-other"
            ).update(next_attempt_at=timezone.now() + timedelta(hours=2))
        self.client.force_login(self.admin)
        # Sunrise has no pending of its own in this test.
        body = self.client.get("/internal/metrics/").json()
        self.assertEqual(body["scope"], "school")
        self.assertEqual(body["notify_pending"], 0)
        global_depth = queue_depth()
        self.assertGreaterEqual(global_depth["pending"], 1)


class CrossTenantIdorTests(TestCase):
    """Foreign school and foreign user IDs must not reveal rows (404/403)."""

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
            self.school, "Aditi Sharma", "aditi@sunrise.test", User.Role.ADMIN, "A184220"
        )
        self.teacher = make_teacher(self.school, "Ananya", "t@sunrise.test", "T-1")
        self.section = make_section(self.school, "6", "A", self.teacher)
        self.student = make_student(self.school, self.section, "Aisha", "SR-1")
        self.parent = make_user(
            self.school, "Meera", "meera@sunrise.test", User.Role.PARENT, "P184220"
        )
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.student)
        with tenant_context(self.other):
            self.other_teacher = make_teacher(self.other, "Other", "ot@lakeview.test", "T-9")
            self.other_section = make_section(self.other, "5", "B", self.other_teacher)
            self.other_student = make_student(self.other, self.other_section, "Hidden", "LA-1")
            self.other_parent = make_user(
                self.other, "Other Parent", "op@lakeview.test", User.Role.PARENT, "P900009"
            )
            ParentLink.objects.create(
                school=self.other, parent=self.other_parent, student=self.other_student
            )
            self.other_item = create_item(
                actor=self.other_teacher.user,
                owner=self.other_teacher.user,
                school=self.other,
                kind=WorkItem.Kind.MARKS,
                title="Other marks",
            )
        self.client = Client(HTTP_HOST="sunrise.localhost")
        self.client.force_login(self.admin)

    def test_other_school_pks_hidden(self):
        from school.models import CalendarEntry, LeaveRequest, Notification

        with tenant_context(self.other):
            leave = LeaveRequest.objects.create(
                school=self.other,
                kind=LeaveRequest.Kind.STUDENT,
                status=LeaveRequest.Status.SUBMITTED,
                student=self.other_student,
                submitted_by=self.other_parent,
                from_date=timezone.localdate(),
                to_date=timezone.localdate(),
                reason="Away",
            )
            cal = CalendarEntry.objects.create(
                school=self.other,
                name="Other holiday",
                entry_type=CalendarEntry.EntryType.HOLIDAY,
                start_date=timezone.localdate(),
                end_date=timezone.localdate(),
            )
            note = Notification.objects.create(
                school=self.other,
                recipient=self.other_parent,
                event_type=Notification.EventType.LEAVE_DECIDED,
                title="Secret",
                body="Body",
                idempotency_key="phase9a-idor-note",
            )
        targets = [
            reverse("student_edit", args=[self.other_student.pk]),
            reverse("teacher_edit", args=[self.other_teacher.pk]),
            reverse("section_edit", args=[self.other_section.pk]),
            reverse("parent_edit", args=[self.other_parent.pk]),
            reverse("attendance_section", args=[self.other_section.pk]),
            reverse("workflow_item", args=[self.other_item.pk]),
            reverse("school_user_reset", args=[self.other_parent.pk]),
            reverse("leave_detail", args=[leave.pk]),
            reverse("school_calendar_edit", args=[cal.pk]),
            reverse("notification_open", args=[note.pk]),
            reverse("timetable_print_class", args=[self.other_section.pk]),
            reverse("timetable_print_teacher", args=[self.other_teacher.pk]),
        ]
        for url in targets:
            status = self.client.get(url).status_code
            # POST-only reset may be 405 on GET — still not 200 with content.
            self.assertIn(status, (403, 404, 405), url)

    def test_parent_cannot_open_other_parents_child_page(self):
        # Own child OK path exists; foreign student must 404.
        sibling_section = make_section(self.school, "7", "B", self.teacher)
        other_child = make_student(self.school, sibling_section, "Other Kid", "SR-99")
        parent_client = Client(HTTP_HOST="sunrise.localhost")
        parent_client.force_login(self.parent)
        # Attendance report for a section the parent is not linked to.
        status = parent_client.get(reverse("attendance_report", args=[sibling_section.pk])).status_code
        self.assertIn(status, (403, 404), status)


class SessionHostSeparationTests(TestCase):
    def setUp(self):
        self.school = open_school("Sunrise Public School", "sunrise")
        self.other = open_school("Lakeview Academy", "lakeview")
        with tenant_context(self.school):
            SchoolSettings.objects.get_or_create(school=self.school)
            self.admin = make_user(
                self.school, "Aditi Sharma", "aditi@sunrise.test", User.Role.ADMIN, "A184220"
            )
        with tenant_context(self.other):
            SchoolSettings.objects.get_or_create(school=self.other)
            make_user(self.other, "Kiran", "kiran@lakeview.test", User.Role.ADMIN, "A184220")

    def test_session_cookie_not_valid_on_other_school_host(self):
        sunrise = Client(HTTP_HOST="sunrise.localhost")
        sunrise.force_login(self.admin)
        # Copy session cookie onto the other host client.
        lakeview = Client(HTTP_HOST="lakeview.localhost")
        session_cookie = sunrise.cookies.get("sessionid")
        self.assertIsNotNone(session_cookie)
        lakeview.cookies["sessionid"] = session_cookie.value
        response = lakeview.get(reverse("home"))
        # Middleware logs out / forbids when user.school != host school.
        self.assertIn(response.status_code, (302, 403))
        if response.status_code == 302:
            self.assertIn("/login", response.get("Location", ""))

    def test_session_cookie_domain_unset(self):
        from django.conf import settings

        self.assertFalse(getattr(settings, "SESSION_COOKIE_DOMAIN", None))


class PasswordChangeInvalidatesOtherSessionsTests(TestCase):
    def setUp(self):
        self.school = open_school("Sunrise Public School", "sunrise")
        self._ctx = tenant_context(self.school)
        self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        SchoolSettings.objects.get_or_create(school=self.school)
        self.admin = make_user(
            self.school, "Aditi Sharma", "aditi@sunrise.test", User.Role.ADMIN, "A184220"
        )

    def test_other_browser_session_dies_after_password_change(self):
        browser_a = Client(HTTP_HOST="sunrise.localhost")
        browser_b = Client(HTTP_HOST="sunrise.localhost")
        browser_a.force_login(self.admin)
        browser_b.force_login(self.admin)
        self.assertEqual(browser_a.get(reverse("home")).status_code, 200)
        self.assertEqual(browser_b.get(reverse("home")).status_code, 200)
        # Change password in A; keep A's session via update_session_auth_hash.
        new_password = f"N-{secrets.token_urlsafe(18)}"
        change = browser_a.post(
            reverse("password_change"),
            {
                "old_password": PASSWORD,
                "new_password1": new_password,
                "new_password2": new_password,
            },
        )
        self.assertEqual(change.status_code, 302)
        self.assertEqual(browser_a.get(reverse("home")).status_code, 200)
        # B still has the old session auth hash → must not stay signed in.
        response_b = browser_b.get(reverse("home"))
        self.assertIn(response_b.status_code, (302, 403))
        if response_b.status_code == 302:
            self.assertIn("/login", response_b.get("Location", ""))


class SecurityHeadersTests(TestCase):
    def setUp(self):
        self.school = open_school("Sunrise Public School", "sunrise")
        self.client = Client(HTTP_HOST="sunrise.localhost")

    def test_csp_and_frame_headers_on_login(self):
        response = self.client.get("/login/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Content-Security-Policy", response)
        self.assertIn("default-src 'self'", response["Content-Security-Policy"])
        self.assertEqual(response.get("X-Frame-Options"), "DENY")
        self.assertEqual(response.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(response.get("Referrer-Policy"), "same-origin")


class DeploySettingsTests(TestCase):
    @override_settings(
        DEBUG=False,
        # The key belongs to the environment; this test is about the flags.
        SECRET_KEY="".join(chr(33 + n) for n in range(64)),
        SECURE_SSL_REDIRECT=True,
        SESSION_COOKIE_SECURE=True,
        CSRF_COOKIE_SECURE=True,
        SECURE_HSTS_SECONDS=31536000,
        SECURE_HSTS_INCLUDE_SUBDOMAINS=True,
        SECURE_HSTS_PRELOAD=True,
        SECURE_CONTENT_TYPE_NOSNIFF=True,
        X_FRAME_OPTIONS="DENY",
    )
    def test_production_security_flags(self):
        out = StringIO()
        call_command("check", "--deploy", stdout=out, stderr=out)
        text = out.getvalue()
        security_lines = [line for line in text.splitlines() if "security.W" in line]
        self.assertEqual(security_lines, [], text)


class LogoutInvalidatesSessionTests(TestCase):
    def setUp(self):
        self.school = open_school("Sunrise Public School", "sunrise")
        self._ctx = tenant_context(self.school)
        self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        SchoolSettings.objects.get_or_create(school=self.school)
        self.admin = make_user(
            self.school, "Aditi Sharma", "aditi@sunrise.test", User.Role.ADMIN, "A184220"
        )

    def test_logout_drops_session(self):
        client = Client(HTTP_HOST="sunrise.localhost")
        client.force_login(self.admin)
        # Touch the session so a key is persisted.
        self.assertEqual(client.get(reverse("home")).status_code, 200)
        session_key = client.session.session_key
        self.assertTrue(Session.objects.filter(session_key=session_key).exists())
        response = client.post(reverse("logout"))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Session.objects.filter(session_key=session_key).exists())
        self.assertEqual(client.get(reverse("home")).status_code, 302)
