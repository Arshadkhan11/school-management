"""First control-panel login, attendance in the grace period, unsubscribe links, reserved names."""

import re
import secrets
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from karobapaar.platform.models import PlatformAuditEvent
from karobapaar.platform.services import RESERVED_SLUGS, PlatformError, create_school
from school.models import Notification, NotificationDelivery, School, SecurityEvent, User
from school.notify import channel_enabled, enqueue_notification
from school.notify_providers import SendResult
from school.notify_worker import process_batch
from school.tests.test_phase1 import make_section, make_student, make_user
from school.tests.test_phase2b import PhaseCase, platform_user
from workflow.models import WorkItem

GOOD = f"G-{secrets.token_urlsafe(18)}"


class CreatePlatformUserTests(TestCase):
    def run_command(self, *args, typed=(GOOD, GOOD), terminal=True):
        self.out, self.err = StringIO(), StringIO()
        with (
            patch("sys.stdin.isatty", return_value=terminal, create=True),
            patch("getpass.getpass", side_effect=list(typed)) as self.asked,
        ):
            call_command("create_platform_user", *args, stdout=self.out, stderr=self.err)

    def test_owner_can_sign_in_and_it_is_audited(self):
        with patch("builtins.input", side_effect=["super", "Asha Owner"]):
            self.run_command()
        user = User.objects.get(username="super")
        self.assertEqual((user.role, user.school, user.login_id), (User.Role.PLATFORM_SUPERUSER, None, "platform:super"))

        event = PlatformAuditEvent.objects.get(action="platform_user_created")
        self.assertEqual((event.source, event.actor), ("server", None))
        self.assertEqual(event.payload, {"username": "super", "role": "platform_superuser"})
        security = SecurityEvent.unscoped.get(action=SecurityEvent.Action.USER_CREATED)
        self.assertEqual((security.username, security.school), ("super", None))
        for text in (self.out.getvalue(), self.err.getvalue(), str(event.payload), security.note):
            self.assertNotIn(GOOD, text)

        self.client.defaults["HTTP_HOST"] = "admin.localhost"
        self.client.post(reverse("login"), {"username": "super", "password": GOOD})
        self.assertEqual(self.client.session.get("_auth_user_id"), str(user.pk))
        self.assertContains(self.client.get(reverse("platform_audit")), "Server command")

    def test_support_role(self):
        self.run_command("--username", "help1", "--name", "Leela Nair", "--role", "platform_support")
        user = User.objects.get(username="help1")
        self.assertEqual((user.role, user.can_record_payment), (User.Role.PLATFORM_SUPPORT, False))

    def test_school_roles_are_refused(self):
        with self.assertRaises(CommandError):
            self.run_command("--username", "x", "--name", "Some One", "--role", "admin")

    def test_normal_password_rules_apply(self):
        args = ("--username", "super", "--name", "Asha Owner")
        with self.assertRaises(CommandError):
            self.run_command(*args, typed=["short", "short", "password123", "password123", GOOD, "different"])
        self.assertIn("at least 10 characters", self.err.getvalue())
        self.assertIn("too common", self.err.getvalue())
        self.assertIn("do not match", self.err.getvalue())
        self.assertFalse(User.objects.exists())
        self.assertFalse(PlatformAuditEvent.objects.exists())

    def test_a_second_try_is_allowed(self):
        self.run_command("--username", "super", "--name", "Asha Owner", typed=["short", "short", GOOD, GOOD])
        self.assertTrue(User.objects.get(username="super").check_password(GOOD))

    def test_existing_or_bad_username_is_refused_before_asking_for_a_password(self):
        platform_user("super", User.Role.PLATFORM_SUPERUSER)
        for name in ("super", "Super", "two words", "a:b"):
            with self.subTest(name), self.assertRaises(CommandError):
                self.run_command("--username", name, "--name", "Asha Owner")
            self.asked.assert_not_called()
        self.assertEqual(User.objects.count(), 1)

    def test_refuses_when_the_password_would_be_visible(self):
        with self.assertRaises(CommandError):
            self.run_command("--username", "super", "--name", "Asha Owner", terminal=False)
        self.asked.assert_not_called()

    def test_ctrl_c_creates_nothing(self):
        with self.assertRaisesMessage(CommandError, "Nothing was created"):
            self.run_command("--username", "super", "--name", "Asha Owner", typed=[KeyboardInterrupt])
        self.assertFalse(User.objects.exists())


@patch("school.views.attendance.day_status", return_value={"working": True, "label": "", "reason": ""})
@patch("school.attendance.day_status", return_value={"working": True, "label": "", "reason": ""})
class GracePeriodAttendanceTests(PhaseCase):
    """A class teacher with one class used to be sent round in circles."""

    def setUp(self):
        super().setUp()
        self.section = make_section(self.school, "4", "A", self.teacher.teacher_profile)
        make_student(self.school, self.section, "Aisha Khan", "SU-1")
        self.client.force_login(self.teacher)

    def start_grace(self):
        self.school.paid_until = timezone.localdate() - timedelta(days=1)
        self.school.save()
        self.assertEqual(self.school.access_state(), School.Access.READ_ONLY)

    def test_register_is_shown_view_only(self, *_):
        self.start_grace()
        for url in (reverse("attendance"), reverse("attendance_section", args=[self.section.pk])):
            page = self.client.get(url)
            self.assertContains(page, "View only")
            self.assertContains(page, "Aisha Khan")
            self.assertNotContains(page, 'type="radio"')
            self.assertNotContains(page, 'name="action"')
        self.assertFalse(WorkItem.objects.exists())

    def test_a_draft_from_before_is_shown_view_only(self, *_):
        self.client.get(reverse("attendance"))
        self.assertEqual(WorkItem.objects.count(), 1)
        self.start_grace()
        page = self.client.get(reverse("attendance"))
        self.assertContains(page, "Aisha Khan")
        self.assertNotContains(page, 'type="radio"')

    def test_marking_still_works_when_paid(self, *_):
        page = self.client.get(reverse("attendance"))
        self.assertContains(page, 'type="radio"')
        self.assertNotContains(page, "View only")


class UnsubscribeLinkTests(PhaseCase):
    def send(self):
        parent = make_user(self.school, "Priya Parent", "priya@home.test", User.Role.PARENT, "P100001")
        enqueue_notification(
            school=self.school,
            recipient=parent,
            event_type=Notification.EventType.LEAVE_DECIDED,
            title="Leave decided",
            body="Your leave was approved.",
            idempotency_key="unsub-link",
        )
        NotificationDelivery.objects.update(next_attempt_at=None)
        with patch("school.notify_worker.get_email_provider") as provider:
            provider.return_value.send.return_value = SendResult(ok=True, provider_message_id="m1")
            process_batch()
            body = provider.return_value.send.call_args.kwargs["body"]
        return parent, re.search(r"Unsubscribe: (\S+)", body).group(1)

    @override_settings(NOTIFY_PUBLIC_BASE_URL="")
    def test_link_opens_on_the_schools_own_address(self):
        parent, url = self.send()
        start = "http://sunrise.localhost:8741"
        self.assertTrue(url.startswith(f"{start}/notifications/unsubscribe/"), url)
        self.client.logout()
        self.assertContains(self.client.get(url.removeprefix(start)), "Unsubscribed")
        self.assertFalse(
            channel_enabled(parent, Notification.EventType.LEAVE_DECIDED, NotificationDelivery.Channel.EMAIL)
        )

    @override_settings(SCHOOL_URL="https://{slug}.example.com")
    def test_live_address(self):
        self.assertTrue(self.send()[1].startswith("https://sunrise.example.com/notifications/unsubscribe/"))


class ReservedNameTests(TestCase):
    def test_schools_cannot_take_our_own_names(self):
        actor, _device = platform_user("super", User.Role.PLATFORM_SUPERUSER)
        wanted = {"admin", "www", "api", "static", "mail", "app", "help", "support", "blog", "status", "platform"}
        self.assertLessEqual(wanted, RESERVED_SLUGS)
        for slug in sorted(wanted):
            with self.subTest(slug), self.assertRaisesMessage(PlatformError, "reserved"):
                create_school(actor=actor, name="Some School", slug=slug.upper(), source="panel")
        self.assertFalse(School.objects.exists())
