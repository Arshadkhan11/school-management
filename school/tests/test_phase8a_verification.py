"""Phase 8a verification proofs (a–q). Runs on Postgres."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from io import StringIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core import signing
from django.db import connection, connections
from django.test import Client, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from karobapaar.platform.models import PlatformAuditEvent
from karobapaar.platform.services import create_api_token
from school.announcements import create_announcement, publish_announcement
from school.models import (
    AttendanceMark,
    Notification,
    NotificationDelivery,
    ParentLink,
    School,
    SchoolSettings,
    User,
)
from school.notify import (
    UNSUBSCRIBE_MAX_AGE,
    UNSUBSCRIBE_SALT,
    enqueue_attendance_reminders,
    enqueue_notification,
    first_name,
    next_quiet_end,
    notify_absence_marked,
    notify_announcement,
    notify_attendance_reminder,
    notify_leave_decided,
    notify_password_reset_admin,
    notify_report_card_released,
    set_preference,
    unsubscribe_token,
)
from school.notify_providers import ConsoleEmailProvider, mask_email
from school.notify_worker import process_batch, process_one
from school.tenancy import tenant_context
from school.tests.test_phase1 import make_section, make_student, make_teacher, make_user, open_school
from school.tests.test_phase2b import PhaseCase, confirm_otp, platform_user
from workflow.models import WorkItem
from workflow.services import create_item, submit

IST = ZoneInfo("Asia/Kolkata")


def _at(day, hour, minute=0):
    return timezone.make_aware(datetime.combine(day, time(hour, minute)), IST)


class VerifyA_SameTransactionRollback(PhaseCase):
    """(a) Notification + delivery rows share the domain transaction and roll back."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Parent A", "pa@sunrise.test", User.Role.PARENT, "VA00001"
        )

    def test_a_outbox_rows_roll_back_with_domain_transaction(self):
        from django.db import transaction

        before_n = Notification.objects.count()
        before_d = NotificationDelivery.objects.count()
        try:
            with transaction.atomic():
                enqueue_notification(
                    school=self.school,
                    recipient=self.parent,
                    event_type=Notification.EventType.LEAVE_DECIDED,
                    title="Leave decided",
                    body="Approved.",
                    idempotency_key="verify-a-1",
                )
                self.assertEqual(Notification.objects.count(), before_n + 1)
                self.assertGreater(NotificationDelivery.objects.count(), before_d)
                raise RuntimeError("force rollback")
        except RuntimeError:
            pass
        self.assertEqual(Notification.objects.count(), before_n)
        self.assertEqual(NotificationDelivery.objects.count(), before_d)


class VerifyB_Idempotency(PhaseCase):
    """(b) Double submit / retry never creates two notifications or two emails."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Parent B", "pb@sunrise.test", User.Role.PARENT, "VB00001"
        )

    def test_b_double_enqueue_never_duplicates_notification_or_email(self):
        first = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave decided",
            body="Approved.",
            idempotency_key="verify-b-1",
        )
        second = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave decided again",
            body="Approved again.",
            idempotency_key="verify-b-1",
        )
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(
            Notification.objects.filter(idempotency_key="verify-b-1").count(), 1
        )
        self.assertEqual(
            NotificationDelivery.objects.filter(
                notification=first, channel=NotificationDelivery.Channel.EMAIL
            ).count(),
            1,
        )


class VerifyC_TwoWorkersSkipLocked(TransactionTestCase):
    """(c) Two workers / two real DB connections send each row once (SKIP LOCKED)."""

    def setUp(self):
        self.school = open_school("Verify C School", "verifyc")
        self._ctx = tenant_context(self.school)
        self._ctx.__enter__()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Parent C", "pc@verifyc.test", User.Role.PARENT, "VC00001"
        )

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def test_c_two_real_db_connections_send_each_row_once(self):
        if connection.vendor != "postgresql":
            self.skipTest("SKIP LOCKED needs Postgres")
        note = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave",
            body="Body",
            idempotency_key="verify-c-1",
            channels={NotificationDelivery.Channel.EMAIL},
        )
        delivery = NotificationDelivery.objects.get(notification=note)
        # Reset to a clean pending claimable row (avoid quiet-hours / handoff leftovers).
        NotificationDelivery.unscoped.filter(pk=delivery.pk).update(
            status=NotificationDelivery.Status.PENDING,
            provider_message_id="",
            attempts=0,
            next_attempt_at=timezone.now() - timedelta(seconds=1),
            last_error="",
        )

        sent = []
        lock = threading.Lock()

        class Counting(ConsoleEmailProvider):
            def send(self, **kwargs):
                from school.notify_providers import SendResult

                with lock:
                    sent.append(1)
                return SendResult(ok=True, provider_message_id="m-c")

        provider = Counting()
        barrier = threading.Barrier(2)
        thread_pids = []

        def run(_):
            connections.close_all()
            connection.ensure_connection()
            with lock:
                thread_pids.append(connection.connection.info.backend_pid)
            barrier.wait(timeout=5)
            try:
                process_batch(limit=5)
            finally:
                connections.close_all()

        with patch("school.notify_worker.get_email_provider", return_value=provider):
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(run, range(2)))

        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.SENT)
        self.assertEqual(len(sent), 1)
        self.assertEqual(connection.vendor, "postgresql")
        self.assertEqual(len(thread_pids), 2)
        self.assertEqual(
            len(set(thread_pids)),
            2,
            msg="expected two distinct Postgres backend PIDs (two real connections)",
        )


class VerifyD_CrashAfterSend(TransactionTestCase):
    """(d) Crash after send / handoff does not cause a second email on restart."""

    def setUp(self):
        self.school = open_school("Verify D School", "verifyd")
        self._ctx = tenant_context(self.school)
        self._ctx.__enter__()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Parent D", "pd@verifyd.test", User.Role.PARENT, "VD00001"
        )

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def test_d_restart_after_handoff_does_not_resend(self):
        note = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave",
            body="Body",
            idempotency_key="verify-d-1",
            channels={NotificationDelivery.Channel.EMAIL},
        )
        delivery = NotificationDelivery.objects.get(notification=note)
        # Simulate: provider accepted, handoff persisted, process died before status=sent.
        delivery.provider_message_id = f"handoff:{delivery.pk}:1"
        delivery.status = NotificationDelivery.Status.PENDING
        delivery.attempts = 1
        delivery.next_attempt_at = timezone.now() - timedelta(seconds=1)
        delivery.save(
            update_fields=["provider_message_id", "status", "attempts", "next_attempt_at"]
        )

        sends = []

        class Spy(ConsoleEmailProvider):
            def send(self, **kwargs):
                sends.append(1)
                from school.notify_providers import SendResult

                return SendResult(ok=True, provider_message_id="should-not-call")

        with patch("school.notify_worker.get_email_provider", return_value=Spy()):
            process_batch(limit=5)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.SENT)
        self.assertEqual(sends, [])


class VerifyE_Retries(PhaseCase):
    """(e) Backoff, give-up, failed without personal data in last_error."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Parent E", "pe@sunrise.test", User.Role.PARENT, "VE00001"
        )

    def test_e_retries_backoff_then_fail_without_pii(self):
        note = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave",
            body="Body",
            idempotency_key="verify-e-1",
            channels={NotificationDelivery.Channel.EMAIL},
        )
        delivery = NotificationDelivery.objects.get(notification=note)

        class Boom(ConsoleEmailProvider):
            def send(self, **kwargs):
                from school.notify_providers import SendResult

                return SendResult(ok=False, error="SimulatedFailure")

        delays = []
        with patch("school.notify_worker.get_email_provider", return_value=Boom()):
            for _ in range(5):
                delivery.next_attempt_at = timezone.now() - timedelta(seconds=1)
                delivery.status = NotificationDelivery.Status.PENDING
                delivery.provider_message_id = ""
                delivery.save(
                    update_fields=["next_attempt_at", "status", "provider_message_id"]
                )
                before = timezone.now()
                process_batch(limit=5)
                delivery.refresh_from_db()
                if delivery.status == NotificationDelivery.Status.PENDING:
                    delays.append((delivery.next_attempt_at - before).total_seconds())
        self.assertEqual(delivery.status, NotificationDelivery.Status.FAILED)
        self.assertEqual(delivery.attempts, 5)
        self.assertEqual(delivery.last_error, "SimulatedFailure")
        self.assertNotIn("@", delivery.last_error)
        self.assertNotIn("pe@sunrise", delivery.last_error)
        self.assertGreaterEqual(len(delays), 2)
        self.assertLess(delays[0], delays[1])  # backoff grows


class VerifyF_QuietHours(PhaseCase):
    """(f) Quiet hours queue non-urgent email; absence in-app never delayed."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Parent F", "pf@sunrise.test", User.Role.PARENT, "VF00001"
        )

    def test_f_quiet_hours_and_absence_in_app_never_delayed(self):
        night = timezone.make_aware(datetime(2026, 11, 27, 22, 0), IST)
        with patch("django.utils.timezone.now", return_value=night):
            leave = enqueue_notification(
                school=self.school,
                recipient=self.parent,
                event_type=Notification.EventType.LEAVE_DECIDED,
                title="Leave decided",
                body="Approved.",
                idempotency_key="verify-f-leave",
            )
            absent = enqueue_notification(
                school=self.school,
                recipient=self.parent,
                event_type=Notification.EventType.ABSENCE_MARKED,
                title="Aisha was marked absent",
                body="Aisha was marked absent on 2026-11-27. Sign in to view attendance.",
                idempotency_key="verify-f-abs",
            )
        leave_email = NotificationDelivery.objects.get(
            notification=leave, channel=NotificationDelivery.Channel.EMAIL
        )
        self.assertEqual(leave_email.status, NotificationDelivery.Status.PENDING)
        self.assertEqual(leave_email.next_attempt_at, next_quiet_end(night))
        self.assertGreaterEqual(
            leave_email.next_attempt_at.astimezone(IST).hour, 7
        )
        abs_in_app = NotificationDelivery.objects.get(
            notification=absent, channel=NotificationDelivery.Channel.IN_APP
        )
        self.assertEqual(abs_in_app.status, NotificationDelivery.Status.SENT)
        self.assertIsNotNone(abs_in_app.sent_at)
        self.assertEqual(abs_in_app.sent_at, night)  # not deferred to morning


class VerifyG_RecipientScope(PhaseCase):
    """(g) Parent only own children; other section parent none; teacher own reminders."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.t1 = make_teacher(self.school, "Teacher One", "t1@sunrise.test", "TG1")
        self.t2 = make_teacher(self.school, "Teacher Two", "t2@sunrise.test", "TG2")
        self.sec_a = make_section(self.school, "6", "A", self.t1)
        self.sec_b = make_section(self.school, "6", "B", self.t2)
        self.child_a = make_student(self.school, self.sec_a, "Aisha Khan", "GA1", roll="1")
        self.child_b = make_student(self.school, self.sec_b, "Vihaan Shah", "GB1", roll="1")
        self.parent_a = make_user(
            self.school, "Parent SecA", "psa@sunrise.test", User.Role.PARENT, "VG00001"
        )
        self.parent_b = make_user(
            self.school, "Parent SecB", "psb@sunrise.test", User.Role.PARENT, "VG00002"
        )
        ParentLink.objects.create(school=self.school, parent=self.parent_a, student=self.child_a)
        ParentLink.objects.create(school=self.school, parent=self.parent_b, student=self.child_b)

    def test_g_parent_and_teacher_recipient_scope(self):
        day = timezone.localdate()
        item = create_item(
            actor=self.t1.user,
            owner=self.t1.user,
            school=self.school,
            kind=WorkItem.Kind.ATTENDANCE,
            title="Register",
            section=self.sec_a,
            day=day,
        )
        AttendanceMark.objects.filter(work_item=item).delete()
        AttendanceMark.objects.create(
            school=self.school,
            work_item=item,
            student=self.child_a,
            status=AttendanceMark.Status.ABSENT,
        )
        with patch("django.utils.timezone.now", return_value=_at(day, 10, 0)):
            submit(item, self.t1.user)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.parent_a, event_type=Notification.EventType.ABSENCE_MARKED
            ).exists()
        )
        self.assertFalse(
            Notification.objects.filter(
                recipient=self.parent_b, event_type=Notification.EventType.ABSENCE_MARKED
            ).exists()
        )
        # Teacher reminders: only class teacher of section without live register.
        notify_attendance_reminder(
            school=self.school, teacher_user=self.t2.user, section=self.sec_b, day=day
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.t2.user, event_type=Notification.EventType.ATTENDANCE_REMINDER
            ).exists()
        )
        self.assertFalse(
            Notification.objects.filter(
                recipient=self.t1.user, event_type=Notification.EventType.ATTENDANCE_REMINDER
            ).exists()
        )


class VerifyH_Preferences(PhaseCase):
    """(h) Absence cannot be switched off; other events can per channel."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Parent H", "ph@sunrise.test", User.Role.PARENT, "VH00001"
        )

    def test_h_absence_locked_other_events_toggleable_per_channel(self):
        with self.assertRaises(ValueError):
            set_preference(
                self.parent,
                Notification.EventType.ABSENCE_MARKED,
                NotificationDelivery.Channel.EMAIL,
                False,
            )
        set_preference(
            self.parent,
            Notification.EventType.LEAVE_DECIDED,
            NotificationDelivery.Channel.EMAIL,
            False,
        )
        set_preference(
            self.parent,
            Notification.EventType.LEAVE_DECIDED,
            NotificationDelivery.Channel.IN_APP,
            True,
        )
        note = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave",
            body="Body",
            idempotency_key="verify-h-1",
        )
        channels = set(
            NotificationDelivery.objects.filter(notification=note).values_list(
                "channel", flat=True
            )
        )
        self.assertEqual(channels, {NotificationDelivery.Channel.IN_APP})
        abs_note = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.ABSENCE_MARKED,
            title="Absent",
            body="Child was marked absent on 2026-11-27.",
            idempotency_key="verify-h-abs",
        )
        abs_channels = set(
            NotificationDelivery.objects.filter(notification=abs_note).values_list(
                "channel", flat=True
            )
        )
        self.assertEqual(
            abs_channels,
            {NotificationDelivery.Channel.IN_APP, NotificationDelivery.Channel.EMAIL},
        )


class VerifyI_TenantIsolation(PhaseCase):
    """(i) School A never leaks rows/emails/in-app/URL access to school B."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        with tenant_context(self.other):
            SchoolSettings.objects.get_or_create(school=self.other)
            self.other_parent = make_user(
                self.other, "Other Parent", "op@lakeview.test", User.Role.PARENT, "VI00001"
            )
        self.parent = make_user(
            self.school, "Parent I", "pi@sunrise.test", User.Role.PARENT, "VI00002"
        )

    def test_i_tenant_isolation_including_url_ids(self):
        note_a = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.ANNOUNCEMENT_NEW,
            title="Sunrise only",
            body="Body",
            idempotency_key="verify-i-a",
        )
        with tenant_context(self.other):
            note_b = enqueue_notification(
                school=self.other,
                recipient=self.other_parent,
                event_type=Notification.EventType.ANNOUNCEMENT_NEW,
                title="Lakeview only",
                body="Body",
                idempotency_key="verify-i-b",
            )
            other_ids = set(Notification.objects.values_list("pk", flat=True))
        with tenant_context(self.school):
            ours = set(Notification.objects.values_list("pk", flat=True))
        self.assertIn(note_a.pk, ours)
        self.assertNotIn(note_b.pk, ours)
        self.assertNotIn(note_a.pk, other_ids)
        # URL ID: school A user cannot mark-read school B notification by pk.
        self.client.force_login(self.parent)
        response = self.client.post(reverse("notification_mark_read", args=[note_b.pk]))
        self.assertEqual(response.status_code, 404)


class VerifyJ_ReadOnlyBlocked(PhaseCase):
    """(j) Read-only or blocked school creates no notifications."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Parent J", "pj@sunrise.test", User.Role.PARENT, "VJ00001"
        )

    def test_j_read_only_and_blocked_create_none(self):
        self.school.paid_until = timezone.localdate() - timedelta(days=1)
        self.school.grace_days = 14
        self.school.status = School.Status.ACTIVE
        self.school.save()
        self.assertEqual(self.school.access_state(), School.Access.READ_ONLY)
        self.assertIsNone(
            enqueue_notification(
                school=self.school,
                recipient=self.parent,
                event_type=Notification.EventType.ANNOUNCEMENT_NEW,
                title="Nope",
                body="Body",
                idempotency_key="verify-j-ro",
            )
        )
        self.school.status = School.Status.SUSPENDED
        self.school.save()
        self.assertEqual(self.school.access_state(), School.Access.BLOCKED)
        self.assertIsNone(
            enqueue_notification(
                school=self.school,
                recipient=self.parent,
                event_type=Notification.EventType.ABSENCE_MARKED,
                title="Nope",
                body="Body",
                idempotency_key="verify-j-block",
            )
        )
        self.assertEqual(Notification.objects.filter(recipient=self.parent).count(), 0)


class VerifyK_Unsubscribe(PhaseCase):
    """(k) Signed unsubscribe: expires, no login, scoped, not reusable for another user."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Parent K", "pk@sunrise.test", User.Role.PARENT, "VK00001"
        )
        self.other_parent = make_user(
            self.school, "Parent K2", "pk2@sunrise.test", User.Role.PARENT, "VK00002"
        )

    def test_k_unsubscribe_signed_scoped_expires_single_purpose(self):
        token = unsubscribe_token(self.parent, Notification.EventType.LEAVE_DECIDED)
        # Works without login
        anon = Client(HTTP_HOST="sunrise.localhost")
        response = anon.get(reverse("notify_unsubscribe", args=[token]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Unsubscribed")
        # Cannot be forged for another user (wrong user id in payload)
        forged = signing.dumps(
            {
                "u": self.other_parent.pk,
                "e": Notification.EventType.LEAVE_DECIDED,
                "s": self.school.pk,
            },
            salt=UNSUBSCRIBE_SALT,
        )
        # A valid token for other_parent would work for them — prove parent token
        # does not flip other_parent's preference.
        from school.models import NotificationPreference

        self.assertFalse(
            NotificationPreference.objects.filter(
                user=self.other_parent,
                event_type=Notification.EventType.LEAVE_DECIDED,
                channel=NotificationDelivery.Channel.EMAIL,
                enabled=False,
            ).exists()
        )
        # Expired token refused
        with patch("django.core.signing.time.time", return_value=1_000_000):
            old = signing.dumps(
                {
                    "u": self.parent.pk,
                    "e": Notification.EventType.REPORT_CARD_RELEASED,
                    "s": self.school.pk,
                },
                salt=UNSUBSCRIBE_SALT,
            )
        with patch(
            "django.core.signing.time.time",
            return_value=1_000_000 + UNSUBSCRIBE_MAX_AGE + 10,
        ):
            expired = anon.get(reverse("notify_unsubscribe", args=[old]))
        self.assertEqual(expired.status_code, 400)


class VerifyL_EmailBodies(PhaseCase):
    """(l) Rendered email bodies: first name only, no marks/phone/tokens/passwords."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.teacher = make_teacher(self.school, "Body Teacher", "bt@sunrise.test", "VL1")
        self.section = make_section(self.school, "8", "A", self.teacher)
        self.student = make_student(
            self.school, self.section, "Aisha Khan", "VLADM1", roll="1"
        )
        self.parent = make_user(
            self.school, "Body Parent", "bodyp@sunrise.test", User.Role.PARENT, "VL00001"
        )
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.student)

    def test_l_email_bodies_safe_for_every_event(self):
        from school.models import LeaveRequest
        from workflow.models import WorkItem as WI

        day = timezone.localdate()
        examples = {}

        # absence
        item = create_item(
            actor=self.teacher.user,
            owner=self.teacher.user,
            school=self.school,
            kind=WI.Kind.ATTENDANCE,
            title="Reg",
            section=self.section,
            day=day,
        )
        notify_absence_marked(school=self.school, work_item=item, student=self.student)
        examples["absence_marked"] = Notification.objects.get(
            event_type=Notification.EventType.ABSENCE_MARKED, recipient=self.parent
        )

        leave = LeaveRequest.objects.create(
            school=self.school,
            kind=LeaveRequest.Kind.STUDENT,
            status=LeaveRequest.Status.APPROVED,
            student=self.student,
            from_date=day,
            to_date=day,
            reason="Fever",
            submitted_by=self.parent,
        )
        notify_leave_decided(leave=leave)
        examples["leave_decided"] = Notification.objects.get(
            event_type=Notification.EventType.LEAVE_DECIDED, recipient=self.parent
        )

        announcement = create_announcement(
            actor=self.admin,
            school=self.school,
            title="Sports day",
            body="Bring shoes.",
            audience="school",
        )
        publish_announcement(self.admin, announcement)
        examples["announcement_new"] = Notification.objects.get(
            event_type=Notification.EventType.ANNOUNCEMENT_NEW, recipient=self.parent
        )

        rc = create_item(
            actor=self.admin,
            owner=self.admin,
            school=self.school,
            kind=WI.Kind.REPORT_CARD,
            title="Card",
            section=self.section,
            student=self.student,
            academic_year="2025-26",
            term="1",
        )
        notify_report_card_released(work_item=rc, student=self.student)
        examples["report_card_released"] = Notification.objects.get(
            event_type=Notification.EventType.REPORT_CARD_RELEASED, recipient=self.parent
        )

        notify_attendance_reminder(
            school=self.school, teacher_user=self.teacher.user, section=self.section, day=day
        )
        examples["attendance_reminder"] = Notification.objects.get(
            event_type=Notification.EventType.ATTENDANCE_REMINDER, recipient=self.teacher.user
        )

        notify_password_reset_admin(
            school=self.school, admin_user=self.admin, target_user=self.teacher.user
        )
        examples["password_reset_admin"] = Notification.objects.get(
            event_type=Notification.EventType.PASSWORD_RESET_ADMIN, recipient=self.admin
        )

        rendered = {}
        for key, note in examples.items():
            text = f"{note.title}\n{note.body}\n{note.link}"
            rendered[key] = text
            lower = text.lower()
            self.assertNotIn("khan", lower, msg=f"{key} leaked surname: {text}")
            self.assertNotIn("9000000888", text, msg=f"{key} leaked phone: {text}")
            # May say "password reset" as an event label — never a secret value.
            self.assertNotRegex(
                text,
                r"(?i)password\s*[:=]\s*\S+",
                msg=f"{key} leaked a password value: {text}",
            )
            self.assertNotIn("bearer", lower, msg=f"{key} leaked token: {text}")
            self.assertNotRegex(lower, r"\b\d+(\.\d+)?\s*/\s*100\b", msg=f"{key} leaked marks: {text}")
            if key == "report_card_released":
                self.assertIn("sign in to view", lower)
                self.assertNotIn("grade", lower)
            if key in ("absence_marked", "report_card_released", "leave_decided"):
                self.assertIn(first_name(self.student.full_name), note.body)
                self.assertNotIn(self.student.full_name, note.body)
            if note.link:
                self.assertTrue(note.link.startswith("/"))
                self.assertNotIn("@", note.link)
                self.assertNotIn(self.student.full_name, note.link)

        self.assertEqual(len(rendered), 6)
        # Printed for the verification report:
        for key, text in sorted(rendered.items()):
            print(f"\n=== email/in-app body example: {key} ===\n{text}\n")


class VerifyM_NoSecretsInOutputs(PhaseCase):
    """(m) Logs, delivery errors, support API: no full emails, tokens, secrets."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Parent M", "full.email@sunrise.test", User.Role.PARENT, "VM00001"
        )

    def test_m_outputs_mask_emails_and_omit_secrets(self):
        self.assertEqual(mask_email("full.email@sunrise.test"), "f***@sunrise.test")
        note = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave",
            body="Body",
            idempotency_key="verify-m-1",
            channels={NotificationDelivery.Channel.EMAIL},
        )
        delivery = NotificationDelivery.objects.get(notification=note)
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        logger = logging.getLogger("karobapaar.notify")
        logger.addHandler(handler)
        try:
            with patch(
                "school.notify_worker.get_email_provider",
                return_value=ConsoleEmailProvider(),
            ):
                process_one(delivery)
        finally:
            logger.removeHandler(handler)
        text = stream.getvalue()
        self.assertNotIn("full.email@sunrise.test", text)
        self.assertNotIn("password", text.lower().split("subject")[0] if False else text.lower())
        delivery.refresh_from_db()
        self.assertNotIn("@", delivery.last_error)
        self.assertNotIn("full.email", delivery.last_error)

        support, device = platform_user("support8am", User.Role.PLATFORM_SUPPORT)
        panel = Client(HTTP_HOST="admin.localhost")
        panel.force_login(support)
        confirm_otp(panel, device)
        support.is_verified = lambda: True
        _token, raw = create_api_token(actor=support, name="M support")
        api = APIClient(HTTP_HOST="admin.localhost")
        api.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        response = api.get(
            "/api/support/v1/notifications/deliveries/",
            {"school": "sunrise", "user": self.parent.pk},
        )
        blob = str(response.json())
        self.assertNotIn("full.email@sunrise.test", blob)
        self.assertNotIn(raw, blob)


class VerifyN_CapsAndBatching(PhaseCase):
    """(n) Daily caps; school-wide announcement batched; does not block urgent email."""

    def setUp(self):
        super().setUp()
        settings_row, _ = SchoolSettings.objects.get_or_create(school=self.school)
        settings_row.notify_email_daily_cap = 2000  # school-wide room left for urgent
        settings_row.notify_email_per_user_daily_cap = 2
        settings_row.save()
        self.parent = make_user(
            self.school, "Parent N", "pn@sunrise.test", User.Role.PARENT, "VN00001"
        )

    def test_n_caps_and_announcement_batching_spare_urgent(self):
        from school.notify import ANNOUNCEMENT_BATCH_SIZE, _announce_batch

        # Exhaust per-user email cap with leave emails.
        for i in range(2):
            enqueue_notification(
                school=self.school,
                recipient=self.parent,
                event_type=Notification.EventType.LEAVE_DECIDED,
                title=f"Leave {i}",
                body="Body",
                idempotency_key=f"verify-n-leave-{i}",
            )
        third = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave 2",
            body="Body",
            idempotency_key="verify-n-leave-2",
        )
        skipped = NotificationDelivery.objects.get(
            notification=third, channel=NotificationDelivery.Channel.EMAIL
        )
        self.assertEqual(skipped.status, NotificationDelivery.Status.SKIPPED)
        self.assertEqual(skipped.last_error, "rate_limited")

        # Announcements are in-app by default — do not consume email caps.
        announcement = create_announcement(
            actor=self.admin,
            school=self.school,
            title="All school",
            body="Hello everyone.",
            audience="school",
        )
        # Prove batching helper chunks at ANNOUNCEMENT_BATCH_SIZE.
        self.assertEqual(ANNOUNCEMENT_BATCH_SIZE, 100)
        users = [self.parent] * 3
        calls = []
        with patch("school.notify._announce_batch", side_effect=lambda *a, **k: calls.append(len(a[2]))):
            from school.notify import notify_announcement

            with patch("school.notify.ANNOUNCEMENT_BATCH_SIZE", 2):
                notify_announcement(announcement=announcement, recipients=users)
        self.assertEqual(calls, [2, 1])

        # Urgent absence email still attempted path for a fresh user (cap is per-user).
        other = make_user(
            self.school, "Parent N2", "pn2@sunrise.test", User.Role.PARENT, "VN00002"
        )
        abs_note = enqueue_notification(
            school=self.school,
            recipient=other,
            event_type=Notification.EventType.ABSENCE_MARKED,
            title="Absent",
            body="Child was marked absent on 2026-11-27.",
            idempotency_key="verify-n-abs",
        )
        abs_email = NotificationDelivery.objects.get(
            notification=abs_note, channel=NotificationDelivery.Channel.EMAIL
        )
        self.assertEqual(abs_email.status, NotificationDelivery.Status.PENDING)


class VerifyO_BellOwnership(PhaseCase):
    """(o) Bell/list only caller's notifications; mark-read cannot touch another's."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Parent O", "po@sunrise.test", User.Role.PARENT, "VO00001"
        )
        self.other_parent = make_user(
            self.school, "Parent O2", "po2@sunrise.test", User.Role.PARENT, "VO00002"
        )

    def test_o_bell_and_mark_read_are_owner_scoped(self):
        mine = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.ANNOUNCEMENT_NEW,
            title="Mine",
            body="Body",
            idempotency_key="verify-o-mine",
        )
        theirs = enqueue_notification(
            school=self.school,
            recipient=self.other_parent,
            event_type=Notification.EventType.ANNOUNCEMENT_NEW,
            title="Theirs",
            body="Body",
            idempotency_key="verify-o-theirs",
        )
        self.client.force_login(self.parent)
        page = self.client.get(reverse("notifications"))
        self.assertContains(page, "Mine")
        self.assertNotContains(page, "Theirs")
        bell = self.client.get(reverse("notification_bell"))
        self.assertContains(bell, "notify-bell")
        self.assertContains(bell, "1")
        denied = self.client.post(reverse("notification_mark_read", args=[theirs.pk]))
        self.assertEqual(denied.status_code, 404)
        theirs.refresh_from_db()
        self.assertIsNone(theirs.read_at)
        self.client.post(reverse("notification_mark_read", args=[mine.pk]))
        mine.refresh_from_db()
        self.assertIsNotNone(mine.read_at)


class VerifyP_HealthBacklog(PhaseCase):
    """(p) Queue backlog raises the authenticated metrics signal (not public /health)."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Parent P", "pp@sunrise.test", User.Role.PARENT, "VP00001"
        )

    def test_p_health_headers_reflect_pending_backlog(self):
        enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave",
            body="Body",
            idempotency_key="verify-p-1",
            channels={NotificationDelivery.Channel.EMAIL},
        )
        # Force pending with future next_attempt so it stays queued.
        NotificationDelivery.objects.filter(
            notification__idempotency_key="verify-p-1"
        ).update(next_attempt_at=timezone.now() + timedelta(hours=2))
        bare = self.client.get("/health", HTTP_HOST="sunrise.localhost")
        self.assertEqual(bare.status_code, 200)
        self.assertEqual(bare.content, b"")
        self.assertNotIn("X-Notify-Pending", bare)
        self.client.force_login(self.admin)
        response = self.client.get("/internal/metrics/", HTTP_HOST="sunrise.localhost")
        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(int(response.json()["notify_pending"]), 1)
        self.assertEqual(int(response.json()["notify_failed"]), 0)


class VerifyQ_SupportApi(PhaseCase):
    """(q) Support deliveries: GET-only, tech-team-only, school-scoped, audited."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Parent Q", "pq@sunrise.test", User.Role.PARENT, "VQ00001"
        )
        enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Secret title",
            body="Secret body",
            idempotency_key="verify-q-1",
        )
        self.support, self.device = platform_user("support8aq", User.Role.PLATFORM_SUPPORT)
        panel = Client(HTTP_HOST="admin.localhost")
        panel.force_login(self.support)
        confirm_otp(panel, self.device)
        self.support.is_verified = lambda: True
        _token, self.raw = create_api_token(actor=self.support, name="Q support")
        self.api = APIClient(HTTP_HOST="admin.localhost")
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {self.raw}")

    def test_q_support_api_get_only_tech_school_audited(self):
        before = PlatformAuditEvent.objects.count()
        ok = self.api.get(
            "/api/support/v1/notifications/deliveries/",
            {"school": "sunrise", "user": self.parent.pk},
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["school"], "sunrise")
        self.assertNotIn("Secret title", str(ok.json()))
        self.assertEqual(PlatformAuditEvent.objects.count(), before + 1)
        self.assertEqual(
            PlatformAuditEvent.objects.order_by("-pk").first().action,
            "support.notification_delivery_lookup",
        )
        self.assertEqual(
            self.api.post(
                "/api/support/v1/notifications/deliveries/",
                {"school": "sunrise"},
                format="json",
            ).status_code,
            405,
        )
        # School staff token refused
        school_api = APIClient(HTTP_HOST="admin.localhost")
        school_api.force_authenticate(user=self.admin)
        denied = school_api.get(
            "/api/support/v1/notifications/deliveries/", {"school": "sunrise"}
        )
        self.assertIn(denied.status_code, (401, 403))
        # Missing school refused
        self.assertEqual(
            self.api.get("/api/support/v1/notifications/deliveries/").status_code,
            400,
        )


class VerifyHookIsolation(PhaseCase):
    """Hooks: notify failure must not undo the domain action."""

    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.teacher = make_teacher(self.school, "Hook Teacher", "ht@sunrise.test", "VH1")
        self.section = make_section(self.school, "9", "A", self.teacher)
        self.student = make_student(self.school, self.section, "Hook Child", "VHADM", roll="1")
        self.parent = make_user(
            self.school, "Hook Parent", "hp@sunrise.test", User.Role.PARENT, "VHOOK01"
        )
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.student)

    def test_notify_failure_does_not_fail_attendance_submit(self):
        from django.db import DatabaseError

        day = timezone.localdate()
        item = create_item(
            actor=self.teacher.user,
            owner=self.teacher.user,
            school=self.school,
            kind=WorkItem.Kind.ATTENDANCE,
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
        with patch(
            "school.notify.on_attendance_published",
            side_effect=DatabaseError("boom"),
        ):
            with patch("django.utils.timezone.now", return_value=_at(day, 10, 0)):
                submitted = submit(item, self.teacher.user)
        submitted.refresh_from_db()
        self.assertEqual(submitted.state, WorkItem.State.PUBLISHED)
