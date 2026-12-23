"""Phase 8a hardening: savepoints, hook metrics, ALO absence, DB email caps."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.db import DatabaseError, connections, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from school.leave import approve_leave, submit_student_leave
from school.models import (
    AttendanceMark,
    LeaveRequest,
    Notification,
    NotificationDelivery,
    NotificationEmailCapCounter,
    ParentLink,
    SchoolSettings,
    User,
)
from school.notify import (
    email_cap_count,
    enqueue_notification,
    notify_hook_failure_count,
    queue_depth,
    reserve_email_cap,
    run_notify_hook,
)
from school.notify_providers import ConsoleEmailProvider
from school.notify_worker import process_batch, process_one
from school.tenancy import tenant_context
from school.tests.test_phase1 import make_section, make_student, make_teacher, make_user, open_school
from school.tests.test_phase2b import PhaseCase
from workflow.models import WorkItem as WI
from workflow.services import create_item, submit


class SavepointIsolationTests(PhaseCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.teacher = make_teacher(self.school, "SP Teacher", "sp@sunrise.test", "SP1")
        self.section = make_section(self.school, "6", "S", self.teacher)
        self.student = make_student(self.school, self.section, "Save Child", "SPADM", roll="1")
        self.parent = make_user(
            self.school, "Save Parent", "spp@sunrise.test", User.Role.PARENT, "SP00001"
        )
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.student)

    def test_db_error_inside_notify_savepoint_attendance_still_commits(self):
        day = timezone.localdate()
        item = create_item(
            actor=self.teacher.user,
            owner=self.teacher.user,
            school=self.school,
            kind=WI.Kind.ATTENDANCE,
            title="Reg",
            section=self.section,
            day=day,
        )
        for student in self.section.students.all():
            AttendanceMark.objects.create(
                school=self.school,
                work_item=item,
                student=student,
                status=AttendanceMark.Status.ABSENT,
            )
        before = notify_hook_failure_count()

        def boom(_item):
            Notification.objects.create(
                school=self.school,
                recipient=self.parent,
                event_type=Notification.EventType.ABSENCE_MARKED,
                title="Will roll back with savepoint",
                body="Body",
                idempotency_key="savepoint-boom-att",
            )
            raise DatabaseError("forced notify db failure")

        with patch("school.notify.on_attendance_published", side_effect=boom):
            submitted = submit(item, self.teacher.user)

        submitted.refresh_from_db()
        self.assertEqual(submitted.state, WI.State.PUBLISHED)
        # Savepoint rolled back the notify write.
        self.assertFalse(
            Notification.objects.filter(idempotency_key="savepoint-boom-att").exists()
        )
        self.assertGreater(notify_hook_failure_count(), before)

    def test_db_error_inside_notify_savepoint_leave_still_commits(self):
        leave = submit_student_leave(
            actor=self.parent,
            student=self.student,
            from_date=timezone.localdate(),
            to_date=timezone.localdate(),
            reason="Fever",
        )
        before = notify_hook_failure_count()

        def boom(**kwargs):
            raise DatabaseError("forced leave notify failure")

        with patch("school.notify.notify_leave_decided", side_effect=boom):
            approved = approve_leave(self.teacher.user, leave)
        approved.refresh_from_db()
        self.assertEqual(approved.status, LeaveRequest.Status.APPROVED)
        self.assertGreater(notify_hook_failure_count(), before)


class HookFailureMetricsTests(PhaseCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)

    def test_hook_failure_logged_counted_and_on_health(self):
        before = notify_hook_failure_count()
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        logger = logging.getLogger("karobapaar.notify")
        logger.addHandler(handler)
        try:

            def boom():
                raise DatabaseError("no peii here")

            run_notify_hook("test_hook", boom)
        finally:
            logger.removeHandler(handler)
        text = stream.getvalue()
        self.assertIn("notify_hook_failed", text)
        self.assertIn("DatabaseError", text)
        self.assertNotIn("@", text)
        self.assertNotIn("password", text.lower())
        self.assertEqual(notify_hook_failure_count(), before + 1)
        depth = queue_depth()
        self.assertEqual(depth["hook_failures"], before + 1)
        response = self.client.get("/health", HTTP_HOST="sunrise.localhost")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")
        self.assertNotIn("X-Notify-Hook-Failures", response)
        self.client.force_login(self.admin)
        metrics = self.client.get("/internal/metrics/", HTTP_HOST="sunrise.localhost")
        self.assertEqual(metrics.status_code, 200)
        self.assertEqual(int(metrics.json()["notify_hook_failures"]), before + 1)


class AbsenceAtLeastOnceTests(TransactionTestCase):
    def setUp(self):
        self.school = open_school("ALO School", "alo")
        self._ctx = tenant_context(self.school)
        self._ctx.__enter__()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "ALO Parent", "alo@alo.test", User.Role.PARENT, "ALO0001"
        )

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def test_absence_email_resends_after_crash_before_mark_sent(self):
        note = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.ABSENCE_MARKED,
            title="Absent",
            body="Child was marked absent on 2026-11-28.",
            idempotency_key="alo-abs-1",
            channels={NotificationDelivery.Channel.EMAIL},
        )
        delivery = NotificationDelivery.objects.get(notification=note)
        delivery.status = NotificationDelivery.Status.PENDING
        delivery.attempts = 1
        delivery.provider_message_id = ""  # crash before any durable mark
        delivery.next_attempt_at = timezone.now() - timedelta(seconds=1)
        delivery.save()

        sends = []

        class Spy(ConsoleEmailProvider):
            def send(self, **kwargs):
                sends.append(1)
                from school.notify_providers import SendResult

                return SendResult(ok=True, provider_message_id="alo-1")

        with patch("school.notify_worker.get_email_provider", return_value=Spy()):
            process_batch(limit=5)
        self.assertEqual(len(sends), 1)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.SENT)

        # Simulate another crash window: reset to pending without provider id
        # (as if crash after send wiped in-memory state but DB never got sent).
        # At-least-once: a fresh pending absence row with no marker must send again.
        delivery.status = NotificationDelivery.Status.PENDING
        delivery.provider_message_id = ""
        delivery.next_attempt_at = timezone.now() - timedelta(seconds=1)
        delivery.save(update_fields=["status", "provider_message_id", "next_attempt_at"])
        with patch("school.notify_worker.get_email_provider", return_value=Spy()):
            process_one(delivery)
        self.assertEqual(len(sends), 2)

    def test_non_absence_still_at_most_once_after_handoff(self):
        note = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave",
            body="Body",
            idempotency_key="alo-leave-1",
            channels={NotificationDelivery.Channel.EMAIL},
        )
        delivery = NotificationDelivery.objects.get(notification=note)
        delivery.provider_message_id = f"handoff:{delivery.pk}:1"
        delivery.status = NotificationDelivery.Status.PENDING
        delivery.attempts = 1
        delivery.next_attempt_at = timezone.now() - timedelta(seconds=1)
        delivery.save()
        sends = []

        class Spy(ConsoleEmailProvider):
            def send(self, **kwargs):
                sends.append(1)
                from school.notify_providers import SendResult

                return SendResult(ok=True, provider_message_id="nope")

        with patch("school.notify_worker.get_email_provider", return_value=Spy()):
            process_batch(limit=5)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.SENT)
        self.assertEqual(sends, [])


class DbEmailCapTests(TransactionTestCase):
    def setUp(self):
        self.school = open_school("Cap School", "capdb")
        self._ctx = tenant_context(self.school)
        self._ctx.__enter__()
        row, _ = SchoolSettings.objects.get_or_create(school=self.school)
        row.notify_email_daily_cap = 100
        row.notify_email_per_user_daily_cap = 100
        row.save()
        self.user = make_user(
            self.school, "Cap User", "cap@capdb.test", User.Role.PARENT, "CAP0001"
        )

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    @skipUnlessDBFeature("has_select_for_update")  # SQLite allows one writer; CI runs this on Postgres
    def test_two_processes_share_database_cap_counts(self):
        """Two real DB connections bump the same counter (not LocMem)."""
        barriers = threading.Barrier(2)
        results = []

        def bump(_):
            connections.close_all()
            with tenant_context(self.school):
                barriers.wait(timeout=5)
                ok = reserve_email_cap(self.school, self.user)
                results.append(ok)
            connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(bump, range(2)))
        self.assertEqual(results.count(True), 2)
        with tenant_context(self.school):
            self.assertEqual(email_cap_count(self.school), 2)
            self.assertEqual(email_cap_count(self.school, user=self.user), 2)
            self.assertEqual(
                NotificationEmailCapCounter.objects.filter(school=self.school).count(),
                2,
            )
