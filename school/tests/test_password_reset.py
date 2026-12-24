"""Forgot password, and the sample-data reset."""

import datetime as dt
import re
import secrets
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from school.models import (
    Notification,
    NotificationDelivery,
    Period,
    School,
    SecurityEvent,
    Section,
    Subject,
    Substitution,
    Teacher,
    TimetableSlot,
    User,
)
from school.notify_providers import SendResult
from school.notify_worker import process_batch
from school.password_reset import LINKS_PER_DAY, request_links
from school.tenancy import tenant_context
from school.tests.test_phase1 import make_user, open_school

NEW = f"N-{secrets.token_urlsafe(18)}"


class Mailbox:
    def __init__(self):
        self.sent = []

    def send(self, **kwargs):
        self.sent.append(kwargs)
        return SendResult(ok=True, provider_message_id=f"m{len(self.sent)}")


class ForgotPasswordTests(TestCase):
    def setUp(self):
        cache.clear()
        self.school = open_school()
        self.other = open_school("Other School", "other")
        with tenant_context(self.school):
            self.user = make_user(self.school, "Meera K", "meera@home.test", User.Role.PARENT, "P100001")
        with tenant_context(self.other):
            self.twin = make_user(self.other, "Meera K", "meera@home.test", User.Role.PARENT, "P100001")
        self.client.defaults["HTTP_HOST"] = "sample.localhost"
        self.mail = Mailbox()

    def ask(self, typed="P100001", **extra):
        return self.client.post(reverse("password_reset"), {"login": typed}, **extra)

    def deliver(self):
        with patch("school.notify_worker.get_email_provider", return_value=self.mail):
            process_batch()
        return self.mail.sent

    def link(self):
        self.ask()
        url = re.search(r"http\S+", self.deliver()[-1]["body"]).group(0)
        self.assertTrue(url.startswith("http://sample.localhost:8741/account/reset/"), url)
        return url.split(":8741", 1)[1]

    def choose(self, path, password=NEW):
        form = self.client.get(path, follow=True)
        return self.client.post(
            form.redirect_chain[-1][0] if form.redirect_chain else path,
            {"new_password1": password, "new_password2": password},
            follow=True,
        )

    def sign_in(self, password):
        return self.client.post(reverse("login"), {"username": "P100001", "password": password})

    def test_whole_journey(self):
        self.assertContains(self.client.get(reverse("login")), reverse("password_reset"))
        User.objects.filter(pk=self.user.pk).update(must_change_password=True)
        done = self.choose(self.link())
        self.assertContains(done, "Your password is changed")
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(NEW))
        self.assertFalse(self.user.must_change_password)
        self.assertEqual(self.sign_in(NEW).status_code, 302)
        event = SecurityEvent.unscoped.get(action=SecurityEvent.Action.PASSWORD_RESET)
        self.assertEqual((event.school, event.username), (self.school, "P100001"))
        self.twin.refresh_from_db()
        self.assertFalse(self.twin.check_password(NEW))

    def test_link_works_once(self):
        path = self.link()
        self.choose(path)
        self.assertContains(self.client.get(path), "This link no longer works")

    def test_link_expires(self):
        path = self.link()
        later = dt.datetime.now() + dt.timedelta(minutes=61)
        with patch("django.contrib.auth.tokens.PasswordResetTokenGenerator._now", return_value=later):
            self.assertContains(self.client.get(path), "This link no longer works")

    def test_link_is_refused_on_another_school(self):
        path = self.link()
        page = self.client.get(path, headers={"host": "other.localhost"})
        self.assertContains(page, "This link no longer works")

    def test_weak_password_is_refused(self):
        self.assertNotContains(self.choose(self.link(), "short"), "Your password is changed")
        self.user.refresh_from_db()
        self.assertFalse(self.user.check_password("short"))

    def test_same_answer_whether_or_not_the_login_exists(self):
        known, unknown = self.ask(), self.ask("P999999")
        self.assertEqual((known.status_code, known.url), (unknown.status_code, unknown.url))
        self.assertEqual(len(self.deliver()), 1)

    def test_email_finds_every_login_in_this_school_only(self):
        with tenant_context(self.school):
            make_user(self.school, "Meera K", "meera@home.test", User.Role.TEACHER, "T100001")
        self.ask("Meera@Home.test")
        bodies = " ".join(m["body"] for m in self.deliver())
        self.assertEqual(len(self.mail.sent), 2)
        self.assertIn("P100001", bodies)
        self.assertIn("T100001", bodies)
        self.assertNotIn("other.localhost", bodies)

    def test_closed_logins_and_missing_emails_get_nothing(self):
        for change in ({"is_active": False}, {"archived_at": timezone.now()}, {"email": ""}):
            with self.subTest(change):
                User.objects.filter(pk=self.user.pk).update(
                    **{"is_active": True, "archived_at": None, "email": "meera@home.test", **change}
                )
                self.ask()
                self.assertEqual(self.deliver(), [])

    def test_login_closed_after_asking_gets_nothing(self):
        self.ask()
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.deliver(), [])

    def test_asking_repeatedly_does_not_flood_the_inbox(self):
        self.ask()
        self.ask()
        self.assertEqual(len(self.deliver()), 1)
        start = timezone.now()
        for n in range(1, 10):
            with patch("school.password_reset.timezone.now", return_value=start + dt.timedelta(minutes=5 * n)):
                Notification.unscoped.update(created_at=start)
                request_links("P100001", self.school)
        self.assertEqual(Notification.unscoped.count(), LINKS_PER_DAY)

    def test_one_connection_is_limited(self):
        with patch("school.views.password_reset.REQUESTS_PER_HOUR", 2):
            self.ask("a")
            self.ask("b")
            self.assertEqual(self.ask("c").status_code, 429)

    def test_the_link_is_never_stored_or_logged(self):
        with self.assertLogs("karobapaar.request", "INFO") as logs, self.assertLogs(
            "karobapaar.notify", "INFO"
        ) as mail_logs:
            path = self.link()
            self.client.get(path)
        token = path.rstrip("/").split("/")[-1]
        stored = str(list(Notification.unscoped.values())) + str(list(NotificationDelivery.unscoped.values()))
        self.assertNotIn(token, stored)
        paths = [getattr(r, "path", "") for r in logs.records]
        self.assertNotIn(token, " ".join(logs.output + mail_logs.output + paths))
        self.assertIn("/account/reset/[link]/", paths)

    def test_a_sign_in_lock_is_cleared(self):
        for _ in range(5):
            self.sign_in("wrong")
        self.assertNotEqual(self.sign_in("wrong").status_code, 302)
        self.choose(self.link())
        self.assertEqual(self.sign_in(NEW).status_code, 302)

    def test_quiet_hours_and_read_only_do_not_block_it(self):
        School.objects.filter(pk=self.school.pk).update(
            paid_until=timezone.localdate() - dt.timedelta(days=1)
        )
        self.school.refresh_from_db()
        self.assertEqual(self.school.access_state(), School.Access.READ_ONLY)
        with patch("school.notify.in_quiet_hours", return_value=True):
            self.assertContains(self.choose(self.link()), "Your password is changed")

    def test_platform_staff_are_not_offered_it(self):
        self.client.defaults["HTTP_HOST"] = "admin.localhost"
        self.assertNotContains(self.client.get(reverse("login")), "Forgot password")
        self.assertEqual(self.client.get(reverse("password_reset")).status_code, 404)

    @override_settings(PLATFORM_HOSTED=True, SCHOOL_URL="https://app.example.com")
    def test_single_address_hosting(self):
        self.assertEqual(request_links("P100001", None), 0)
        self.assertEqual(request_links("sample:P100001", None), 1)
        self.assertIn("https://app.example.com/account/reset/", self.deliver()[0]["body"])


class SeedResetTests(TestCase):
    def test_reset_clears_a_school_that_is_in_use(self):
        call_command("seed", "--reset")
        school = School.objects.get(slug="sunrise")
        with tenant_context(school):
            section, teachers = Section.objects.first(), list(Teacher.objects.all()[:2])
            admin = User.objects.get(school=school, role=User.Role.ADMIN)
            subject = Subject.objects.create(school=school, name="Maths", code="MATH")
            period = Period.objects.create(
                school=school, number=1, name="P1", start_time=dt.time(8), end_time=dt.time(9)
            )
            from school.timetable import open_timetable_for, set_lesson
            from workflow.services import publish_timetable_directly

            set_lesson(section, admin, weekdays=[0], period=period, subject=subject, teacher=teachers[0])
            publish_timetable_directly(open_timetable_for(section), admin)
            Substitution.objects.create(
                school=school, day=dt.date(2027, 1, 4), section=section, period=period, subject=subject,
                absent_teacher=teachers[0], substitute=teachers[1], assigned_by=admin,
            )
        call_command("seed", "--reset")
        self.assertEqual(School.objects.count(), 2)
        for model in (TimetableSlot, Substitution, Period, Subject):
            self.assertEqual(model.unscoped.count(), 0, model)
