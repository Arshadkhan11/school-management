"""Phase 8a: notification outbox, worker, preferences, unsubscribe, support API."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from io import StringIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core import signing
from django.core.management import call_command
from django.db import connection, transaction
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from karobapaar.platform.models import PlatformAuditEvent
from karobapaar.platform.services import create_api_token
from school.announcements import create_announcement, publish_announcement
from school.leave import approve_leave, reject_leave, submit_student_leave
from school.models import (
    AttendanceMark,
    Notification,
    NotificationDelivery,
    NotificationPreference,
    ParentLink,
    School,
    SchoolSettings,
    User,
)
from school.notify import (
    DEFAULT_CHANNELS,
    UNSUBSCRIBE_SALT,
    channel_enabled,
    enqueue_notification,
    in_quiet_hours,
    next_quiet_end,
    parse_unsubscribe_token,
    set_preference,
    unsubscribe_token,
)
from school.notify_providers import ConsoleEmailProvider
from school.notify_worker import process_batch, process_one
from school.people_services import reset_school_user_password
from school.tenancy import tenant_context
from school.tests.test_phase1 import make_section, make_student, make_teacher, make_user, open_school
from school.tests.test_phase2b import PhaseCase, confirm_otp, platform_user
from workflow.models import WorkItem
from workflow.services import create_item, submit

IST = ZoneInfo("Asia/Kolkata")


def _at(day, hour, minute=0):
    return timezone.make_aware(datetime.combine(day, time(hour, minute)), IST)


class NotifyDefaultsTests(PhaseCase):
    def test_default_channels_match_phase_brief(self):
        self.assertEqual(
            DEFAULT_CHANNELS[Notification.EventType.ABSENCE_MARKED],
            {NotificationDelivery.Channel.IN_APP, NotificationDelivery.Channel.EMAIL},
        )
        self.assertEqual(
            DEFAULT_CHANNELS[Notification.EventType.ANNOUNCEMENT_NEW],
            {NotificationDelivery.Channel.IN_APP},
        )
        self.assertEqual(
            DEFAULT_CHANNELS[Notification.EventType.PASSWORD_RESET_ADMIN],
            {NotificationDelivery.Channel.IN_APP},
        )


class OutboxTransactionTests(PhaseCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Priya Parent", "priya@sunrise.test", User.Role.PARENT, "P100001"
        )

    def test_outbox_rows_roll_back_with_the_transaction(self):
        before_n = Notification.objects.count()
        before_d = NotificationDelivery.objects.count()
        try:
            with transaction.atomic():
                enqueue_notification(
                    school=self.school,
                    recipient=self.parent,
                    event_type=Notification.EventType.LEAVE_DECIDED,
                    title="Leave decided",
                    body="Your leave was approved.",
                    idempotency_key="rollback-key-1",
                )
                self.assertEqual(Notification.objects.count(), before_n + 1)
                raise RuntimeError("force rollback")
        except RuntimeError:
            pass
        self.assertEqual(Notification.objects.count(), before_n)
        self.assertEqual(NotificationDelivery.objects.count(), before_d)

    def test_idempotent_on_retry_and_double_submit(self):
        first = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave decided",
            body="Approved.",
            idempotency_key="idem-1",
        )
        second = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave decided again",
            body="Approved again.",
            idempotency_key="idem-1",
        )
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(
            Notification.objects.filter(recipient=self.parent, idempotency_key="idem-1").count(),
            1,
        )
        self.assertEqual(
            NotificationDelivery.objects.filter(notification=first).count(),
            2,  # in_app + email
        )


class QuietHoursAndPrefsTests(PhaseCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Quiet Parent", "quiet@sunrise.test", User.Role.PARENT, "P100002"
        )

    def test_quiet_hours_queue_non_urgent_email(self):
        night = timezone.make_aware(datetime(2026, 11, 27, 22, 30), IST)
        with patch("django.utils.timezone.now", return_value=night):
            self.assertTrue(in_quiet_hours())
            note = enqueue_notification(
                school=self.school,
                recipient=self.parent,
                event_type=Notification.EventType.LEAVE_DECIDED,
                title="Leave decided",
                body="Approved.",
                idempotency_key="quiet-1",
            )
        email = NotificationDelivery.objects.get(
            notification=note, channel=NotificationDelivery.Channel.EMAIL
        )
        self.assertEqual(email.status, NotificationDelivery.Status.PENDING)
        self.assertEqual(email.next_attempt_at, next_quiet_end(night))

    def test_absence_email_is_urgent_during_quiet_hours(self):
        night = timezone.make_aware(datetime(2026, 11, 27, 22, 30), IST)
        with patch("django.utils.timezone.now", return_value=night):
            note = enqueue_notification(
                school=self.school,
                recipient=self.parent,
                event_type=Notification.EventType.ABSENCE_MARKED,
                title="Absent",
                body="Child was marked absent on 2026-11-27.",
                idempotency_key="quiet-abs-1",
            )
        email = NotificationDelivery.objects.get(
            notification=note, channel=NotificationDelivery.Channel.EMAIL
        )
        self.assertEqual(email.status, NotificationDelivery.Status.PENDING)
        self.assertEqual(email.next_attempt_at, night)

    def test_preferences_respected_and_absence_locked(self):
        set_preference(
            self.parent,
            Notification.EventType.LEAVE_DECIDED,
            NotificationDelivery.Channel.EMAIL,
            False,
        )
        self.assertFalse(
            channel_enabled(
                self.parent,
                Notification.EventType.LEAVE_DECIDED,
                NotificationDelivery.Channel.EMAIL,
            )
        )
        with self.assertRaises(ValueError):
            set_preference(
                self.parent,
                Notification.EventType.ABSENCE_MARKED,
                NotificationDelivery.Channel.EMAIL,
                False,
            )
        note = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave decided",
            body="Approved.",
            idempotency_key="pref-1",
        )
        channels = set(
            NotificationDelivery.objects.filter(notification=note).values_list("channel", flat=True)
        )
        self.assertEqual(channels, {NotificationDelivery.Channel.IN_APP})


class ParentScopeAndReadonlyTests(PhaseCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.teacher = make_teacher(self.school, "Class Teacher", "ct@sunrise.test", "T-88")
        self.section = make_section(self.school, "6", "A", self.teacher)
        self.aisha = make_student(self.school, self.section, "Aisha Khan", "ADM-A1", roll="1")
        self.vihaan = make_student(self.school, self.section, "Vihaan Shah", "ADM-V1", roll="2")
        self.parent_a = make_user(
            self.school, "Parent A", "pa@sunrise.test", User.Role.PARENT, "PA00001"
        )
        self.parent_b = make_user(
            self.school, "Parent B", "pb@sunrise.test", User.Role.PARENT, "PB00001"
        )
        ParentLink.objects.create(school=self.school, parent=self.parent_a, student=self.aisha)
        ParentLink.objects.create(school=self.school, parent=self.parent_b, student=self.vihaan)

    def test_parent_only_gets_own_child_absence(self):
        day = timezone.localdate()
        item = create_item(
            actor=self.teacher.user,
            owner=self.teacher.user,
            school=self.school,
            kind=WorkItem.Kind.ATTENDANCE,
            title="Register",
            section=self.section,
            day=day,
        )
        AttendanceMark.objects.filter(work_item=item).delete()
        AttendanceMark.objects.create(
            school=self.school,
            work_item=item,
            student=self.aisha,
            status=AttendanceMark.Status.ABSENT,
        )
        AttendanceMark.objects.create(
            school=self.school,
            work_item=item,
            student=self.vihaan,
            status=AttendanceMark.Status.PRESENT,
        )
        with patch("django.utils.timezone.now", return_value=_at(day, 10, 0)):
            submit(item, self.teacher.user)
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

    def test_read_only_school_enqueues_nothing(self):
        self.school.paid_until = timezone.localdate() - timedelta(days=1)
        self.school.status = School.Status.ACTIVE
        self.school.grace_days = 14
        self.school.save()
        self.assertEqual(self.school.access_state(), School.Access.READ_ONLY)
        result = enqueue_notification(
            school=self.school,
            recipient=self.parent_a,
            event_type=Notification.EventType.ANNOUNCEMENT_NEW,
            title="Hello",
            body="Body",
            idempotency_key="ro-1",
        )
        self.assertIsNone(result)
        self.assertEqual(Notification.objects.filter(recipient=self.parent_a).count(), 0)


class TenantIsolationNotifyTests(PhaseCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        with tenant_context(self.other):
            SchoolSettings.objects.get_or_create(school=self.other)
            self.other_admin = make_user(
                self.other, "Other Admin", "oa@lakeview.test", User.Role.ADMIN, "A184220"
            )
            self.other_parent = make_user(
                self.other, "Other Parent", "op@lakeview.test", User.Role.PARENT, "OP00001"
            )

    def test_school_a_never_sees_school_b_notifications(self):
        enqueue_notification(
            school=self.school,
            recipient=self.admin,
            event_type=Notification.EventType.PASSWORD_RESET_ADMIN,
            title="Reset",
            body="You reset someone.",
            idempotency_key="iso-a",
        )
        with tenant_context(self.other):
            enqueue_notification(
                school=self.other,
                recipient=self.other_parent,
                event_type=Notification.EventType.ANNOUNCEMENT_NEW,
                title="Other",
                body="Other body",
                idempotency_key="iso-b",
            )
            other_ids = set(Notification.objects.values_list("pk", flat=True))
        with tenant_context(self.school):
            ours = set(Notification.objects.values_list("pk", flat=True))
        self.assertTrue(ours)
        self.assertTrue(other_ids)
        self.assertFalse(ours & other_ids)


class UnsubscribeTests(PhaseCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Unsub Parent", "unsub@sunrise.test", User.Role.PARENT, "PU00001"
        )

    def test_signed_unsubscribe_is_scoped_and_single_purpose(self):
        token = unsubscribe_token(self.parent, Notification.EventType.LEAVE_DECIDED)
        user, event = parse_unsubscribe_token(token)
        self.assertEqual(user.pk, self.parent.pk)
        self.assertEqual(event, Notification.EventType.LEAVE_DECIDED)
        # Tamper school id in payload
        bad = signing.dumps(
            {"u": self.parent.pk, "e": Notification.EventType.LEAVE_DECIDED, "s": 999999},
            salt=UNSUBSCRIBE_SALT,
        )
        with self.assertRaises(User.DoesNotExist):
            parse_unsubscribe_token(bad)
        # Absence cannot be unsubscribed
        with self.assertRaises(signing.BadSignature):
            parse_unsubscribe_token(
                unsubscribe_token(self.parent, Notification.EventType.ABSENCE_MARKED)
            )
        response = self.client.get(reverse("notify_unsubscribe", args=[token]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Unsubscribed")
        pref = NotificationPreference.objects.get(
            user=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            channel=NotificationDelivery.Channel.EMAIL,
        )
        self.assertFalse(pref.enabled)


class WorkerAndRetryTests(TransactionTestCase):
    def setUp(self):
        self.school = open_school("Worker School", "worker")
        self._ctx = tenant_context(self.school)
        self._ctx.__enter__()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Worker Parent", "wp@worker.test", User.Role.PARENT, "PW00001"
        )

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def test_retries_then_gives_up(self):
        note = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave",
            body="Body",
            idempotency_key="retry-1",
            channels={NotificationDelivery.Channel.EMAIL},
        )
        delivery = NotificationDelivery.objects.get(notification=note)

        class Boom(ConsoleEmailProvider):
            def send(self, **kwargs):
                from school.notify_providers import SendResult

                return SendResult(ok=False, error="SimulatedFailure")

        with patch("school.notify_worker.get_email_provider", return_value=Boom()):
            for _ in range(5):
                delivery.next_attempt_at = timezone.now() - timedelta(seconds=1)
                delivery.status = NotificationDelivery.Status.PENDING
                delivery.save(update_fields=["next_attempt_at", "status"])
                process_batch(limit=10)
                delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.FAILED)
        self.assertEqual(delivery.attempts, 5)
        self.assertEqual(delivery.last_error, "SimulatedFailure")
        self.assertNotIn("@", delivery.last_error)

    def test_two_workers_send_once(self):
        if connection.vendor != "postgresql":
            self.skipTest("SKIP LOCKED concurrency needs Postgres")
        note = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave",
            body="Body",
            idempotency_key="once-1",
            channels={NotificationDelivery.Channel.EMAIL},
        )
        delivery = NotificationDelivery.objects.get(notification=note)
        delivery.next_attempt_at = timezone.now() - timedelta(seconds=1)
        delivery.save(update_fields=["next_attempt_at"])
        sent = []

        class Counting(ConsoleEmailProvider):
            def send(self, **kwargs):
                from school.notify_providers import SendResult

                sent.append(1)
                return SendResult(ok=True, provider_message_id="m1")

        def run(_):
            # Each thread needs its own DB connection for SKIP LOCKED.
            connection.close()
            try:
                process_batch(limit=5)
            finally:
                connection.close()

        provider = Counting()
        with patch("school.notify_worker.get_email_provider", return_value=provider):
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(run, range(2)))
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.SENT)
        self.assertEqual(len(sent), 1)


class AnnouncementBatchAndUITests(PhaseCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.teacher = make_teacher(self.school, "Ann Teacher", "at@sunrise.test", "T-77")
        self.section = make_section(self.school, "5", "B", self.teacher)
        self.student = make_student(self.school, self.section, "Child One", "ADM-C1")
        self.parent = make_user(
            self.school, "Ann Parent", "annp@sunrise.test", User.Role.PARENT, "PAN0001"
        )
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.student)

    def test_announcement_fanout_in_app_only_by_default(self):
        announcement = create_announcement(
            actor=self.admin,
            school=self.school,
            title="Sports day",
            body="Bring shoes.",
            audience="school",
            section_ids=[],
        )
        publish_announcement(self.admin, announcement)
        notes = Notification.objects.filter(
            event_type=Notification.EventType.ANNOUNCEMENT_NEW, recipient=self.parent
        )
        self.assertEqual(notes.count(), 1)
        deliveries = NotificationDelivery.objects.filter(notification=notes.get())
        self.assertEqual(
            set(deliveries.values_list("channel", flat=True)),
            {NotificationDelivery.Channel.IN_APP},
        )

    def test_in_app_read_unread_and_bell(self):
        enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.ANNOUNCEMENT_NEW,
            title="Hello",
            body="Body text",
            link="/announcements/",
            idempotency_key="ui-1",
        )
        self.client.force_login(self.parent)
        page = self.client.get(reverse("notifications"))
        self.assertContains(page, "Hello")
        self.assertContains(page, "notify-bell")
        note = Notification.objects.get(recipient=self.parent, idempotency_key="ui-1")
        self.assertIsNone(note.read_at)
        self.client.post(reverse("notification_mark_read", args=[note.pk]))
        note.refresh_from_db()
        self.assertIsNotNone(note.read_at)
        enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.ANNOUNCEMENT_NEW,
            title="Second",
            body="More",
            idempotency_key="ui-2",
        )
        self.client.post(reverse("notification_mark_all_read"))
        self.assertFalse(
            Notification.objects.filter(recipient=self.parent, read_at__isnull=True).exists()
        )


class DomainHookTests(PhaseCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.teacher = make_teacher(self.school, "Leave Teacher", "lt@sunrise.test", "T-66")
        self.section = make_section(self.school, "7", "C", self.teacher)
        self.student = make_student(self.school, self.section, "Leave Child", "ADM-L1")
        self.parent = make_user(
            self.school, "Leave Parent", "lp@sunrise.test", User.Role.PARENT, "PL00001"
        )
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.student)

    def test_leave_decide_and_password_reset_hooks(self):
        leave = submit_student_leave(
            actor=self.parent,
            student=self.student,
            from_date=timezone.localdate(),
            to_date=timezone.localdate(),
            reason="Fever",
        )
        approve_leave(self.teacher.user, leave)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.parent, event_type=Notification.EventType.LEAVE_DECIDED
            ).exists()
        )
        teacher_user = self.teacher.user
        reset_school_user_password(actor=self.admin, school=self.school, user=teacher_user)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin, event_type=Notification.EventType.PASSWORD_RESET_ADMIN
            ).exists()
        )

    def test_no_secrets_in_delivery_errors_or_logs(self):
        note = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave",
            body="Body without marks",
            idempotency_key="safe-1",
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
        text = stream.getvalue().lower()
        self.assertNotIn("password", text)
        self.assertNotIn("secret", text)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.SENT)
        self.assertEqual(delivery.last_error, "")


class SupportNotifyApiTests(PhaseCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Support Parent", "sp@sunrise.test", User.Role.PARENT, "PS00001"
        )
        note = enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Secret title should not appear",
            body="Secret body should not appear",
            idempotency_key="sup-1",
        )
        self.delivery = NotificationDelivery.objects.filter(notification=note).first()
        self.support, self.device = platform_user("support8a", User.Role.PLATFORM_SUPPORT)
        panel = Client(HTTP_HOST="admin.localhost")
        panel.force_login(self.support)
        confirm_otp(panel, self.device)
        self.support.is_verified = lambda: True
        _token, self.raw = create_api_token(actor=self.support, name="Notify support")
        self.api = APIClient(HTTP_HOST="admin.localhost")
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {self.raw}")

    def test_support_deliveries_readonly_audited_no_body(self):
        before = PlatformAuditEvent.objects.count()
        response = self.api.get(
            "/api/support/v1/notifications/deliveries/",
            {"school": "sunrise", "user": self.parent.pk},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["school"], "sunrise")
        self.assertTrue(body["deliveries"])
        blob = str(body)
        self.assertNotIn("Secret title", blob)
        self.assertNotIn("Secret body", blob)
        self.assertEqual(PlatformAuditEvent.objects.count(), before + 1)
        event = PlatformAuditEvent.objects.order_by("-pk").first()
        self.assertEqual(event.action, "support.notification_delivery_lookup")
        # POST refused
        denied = self.api.post(
            "/api/support/v1/notifications/deliveries/",
            {"school": "sunrise"},
            format="json",
        )
        self.assertEqual(denied.status_code, 405)


class HealthNotifyHeadersTests(PhaseCase):
    def test_health_is_bare_metrics_on_internal(self):
        response = self.client.get("/health", HTTP_HOST="sunrise.localhost")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")
        self.assertNotIn("X-Notify-Pending", response)
        self.assertNotIn("X-Notify-Failed", response)
        self.client.force_login(self.admin)
        metrics = self.client.get("/internal/metrics/", HTTP_HOST="sunrise.localhost")
        self.assertEqual(metrics.status_code, 200)
        self.assertIn("notify_pending", metrics.json())
        self.assertIn("notify_failed", metrics.json())


class WorkerCommandTests(PhaseCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.parent = make_user(
            self.school, "Cmd Parent", "cmd@sunrise.test", User.Role.PARENT, "PC00001"
        )

    @patch("school.notify.in_quiet_hours", return_value=False)  # must pass at night too
    def test_management_command_once(self, _quiet):
        enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave",
            body="Body",
            idempotency_key="cmd-1",
            channels={NotificationDelivery.Channel.EMAIL},
        )
        with patch(
            "school.notify_worker.get_email_provider",
            return_value=ConsoleEmailProvider(),
        ):
            call_command("notify_worker", "--once", "--skip-reminders")
        delivery = NotificationDelivery.objects.get(
            notification__idempotency_key="cmd-1", channel=NotificationDelivery.Channel.EMAIL
        )
        self.assertEqual(delivery.status, NotificationDelivery.Status.SENT)
