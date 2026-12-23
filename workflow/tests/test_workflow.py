import html
import inspect
import threading
import traceback
from datetime import datetime, timedelta
from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import close_old_connections
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from datetime import time

from school.models import Period, School, Subject, TimetableSlot, User
from school.seed import reset_demo, seed_demo
from school.tests.threads import closes_connection
from school.tenancy import tenant_context
from school.tests.test_phase1 import PASSWORD, make_section, make_teacher, make_user, open_school
from workflow import rules, views
from workflow.admin import AuditEventAdmin
from workflow.models import AuditEvent, AuditImmutable, WorkItem
from workflow.services import (
    WorkflowError,
    approve,
    create_item,
    edit,
    publish,
    publish_due_items,
    request_correction,
    return_to_author,
    submit,
)


def at(hour, minute=0, second=0, day=4):
    moment = datetime(2026, 11, day, hour, minute, second)
    return timezone.make_aware(moment, timezone.get_current_timezone())


class WorkflowCase(TestCase):
    def assertPageContains(self, response, needle, status_code=200):
        self.assertEqual(response.status_code, status_code)
        self.assertIn(needle, html.unescape(response.content.decode()))

    def setUp(self):
        self.school = open_school()
        self._tenant = tenant_context(self.school)
        self._tenant.__enter__()
        self.addCleanup(self._tenant.__exit__, None, None, None)
        self.client.defaults["HTTP_HOST"] = "sample.localhost"
        self.admin = make_user(self.school, "Aditi Sharma", "aditi@sampleschool.edu.in", User.Role.ADMIN)
        self.other_admin = make_user(self.school, "Vikram Rao", "vikram@sampleschool.edu.in", User.Role.ADMIN)
        self.teacher = make_teacher(self.school, "Ananya Iyer", "ananya@sampleschool.edu.in", "T-201").user
        self.coordinator = make_user(
            self.school, "Neha Kapoor", "neha@sampleschool.edu.in", User.Role.COORDINATOR
        )
        self.parent = make_user(self.school, "Meera Kulkarni", "meera@sampleschool.edu.in", User.Role.PARENT)
        self.section = make_section(self.school, "6", "A")
        self._teacher_profile = self.teacher.teacher_profile

    def _seed_timetable_slot(self, item):
        """Workflow tests need one real slot before submit (Phase 5 rule)."""
        period, _ = Period.objects.get_or_create(
            school=self.school,
            number=1,
            defaults={
                "name": "Period 1",
                "start_time": time(9, 0),
                "end_time": time(9, 45),
                "is_break": False,
            },
        )
        subject, _ = Subject.objects.get_or_create(
            school=self.school,
            code="MATH",
            defaults={"name": "Mathematics"},
        )
        TimetableSlot.objects.get_or_create(
            school=self.school,
            work_item=item,
            weekday=0,
            period=period,
            defaults={
                "section": item.section,
                "subject": subject,
                "teacher": self._teacher_profile,
            },
        )
        return item

    def draft(self, kind, owner=None, title=None):
        owner = owner or self.teacher
        item = create_item(
            actor=owner,
            owner=owner,
            school=self.school,
            kind=kind,
            title=title or f"Test {kind}",
            section=self.section,
        )
        if kind == WorkItem.Kind.TIMETABLE:
            self._seed_timetable_slot(item)
        return item

class RulesTests(WorkflowCase):
    def test_rules_name_every_kind(self):
        self.assertIs(WorkItem.Kind, rules.Kind)
        self.assertEqual(set(WorkItem.Kind.values), rules.ALL_KINDS)
        self.assertEqual(
            set(WorkItem.State.values),
            {"draft", "submitted", "returned", "approved", "published"},
        )


class TransitionTests(WorkflowCase):
    def test_attendance_goes_live_on_submit_and_rejects_review_steps(self):
        item = self.draft(WorkItem.Kind.ATTENDANCE)
        before = item.events.count()
        with self.assertRaises(WorkflowError):
            approve(item, self.coordinator)
        with self.assertRaises(WorkflowError):
            publish(item, self.coordinator)
        with self.assertRaises(WorkflowError):
            return_to_author(item, self.coordinator, "Please check the absentees.")
        item = submit(item, self.teacher)
        self.assertEqual(item.state, WorkItem.State.PUBLISHED)
        self.assertTrue(item.is_live)
        self.assertEqual(item.events.count(), before + 1)
        event = item.events.order_by("pk").last()
        self.assertEqual(event.action, AuditEvent.Action.SUBMIT)
        self.assertEqual(event.state_before, WorkItem.State.DRAFT)
        self.assertEqual(event.state_after, WorkItem.State.PUBLISHED)
        with self.assertRaises(WorkflowError):
            submit(item, self.teacher)

    def test_timetable_needs_approval_and_that_approval_publishes_it(self):
        item = self.draft(WorkItem.Kind.TIMETABLE)
        with self.assertRaises(WorkflowError):
            approve(item, self.coordinator)
        item = submit(item, self.teacher)
        self.assertEqual(item.state, WorkItem.State.SUBMITTED)
        self.assertFalse(item.is_live)
        with self.assertRaises(PermissionDenied):
            approve(item, self.teacher)
        with self.assertRaises(WorkflowError):
            publish(item, self.coordinator)
        before = item.events.count()
        item = approve(item, self.coordinator)
        self.assertEqual(item.state, WorkItem.State.PUBLISHED)
        self.assertTrue(item.is_live)
        self.assertEqual(item.approved_by, self.coordinator)
        self.assertEqual(item.published_by, self.coordinator)
        self.assertEqual(item.events.count(), before + 1)
        self.assertEqual(item.events.order_by("pk").last().action, AuditEvent.Action.APPROVE)

    def test_timetable_can_be_returned_and_submitted_again(self):
        item = self.draft(WorkItem.Kind.TIMETABLE)
        item = submit(item, self.teacher)
        item = return_to_author(item, self.coordinator, "Wednesday is missing.")
        self.assertEqual(item.state, WorkItem.State.RETURNED)
        returned = item.events.order_by("pk").last()
        self.assertEqual(returned.action, AuditEvent.Action.RETURN)
        self.assertEqual(returned.state_before, WorkItem.State.SUBMITTED)
        self.assertEqual(returned.state_after, WorkItem.State.RETURNED)
        self.assertIn("Wednesday", returned.note)
        item = edit(item, self.teacher, {"title": "Class 6 A timetable, Wednesday added"})
        item = submit(item, self.teacher)
        self.assertEqual(item.state, WorkItem.State.SUBMITTED)
        with self.assertRaises(WorkflowError):
            edit(item, self.teacher, {"title": "Too late to edit"})

    def test_marks_approval_does_not_publish(self):
        item = self._to_approved(WorkItem.Kind.MARKS)
        self.assertEqual(item.state, WorkItem.State.APPROVED)
        self.assertIsNone(item.published_at)
        self.assertFalse(item.is_live)
        approved = item.events.order_by("pk").last()
        self.assertEqual(approved.action, AuditEvent.Action.APPROVE)
        self.assertEqual(approved.state_before, WorkItem.State.SUBMITTED)
        self.assertEqual(approved.state_after, WorkItem.State.APPROVED)

    def test_report_card_approval_does_not_publish(self):
        item = self._to_approved(WorkItem.Kind.REPORT_CARD)
        self.assertEqual(item.state, WorkItem.State.APPROVED)
        self.assertFalse(item.is_live)

    def test_marks_and_report_cards_publish_now(self):
        for kind in (WorkItem.Kind.MARKS, WorkItem.Kind.REPORT_CARD):
            with self.subTest(kind=kind):
                item = self._to_approved(kind)
                before = item.events.count()
                with self.assertRaises(WorkflowError):
                    publish(self.draft(kind), self.coordinator)
                item = publish(item, self.coordinator)
                self.assertEqual(item.state, WorkItem.State.PUBLISHED)
                self.assertTrue(item.is_live)
                self.assertEqual(item.published_by, self.coordinator)
                self.assertEqual(item.events.count(), before + 1)
                event = item.events.order_by("pk").last()
                self.assertEqual(event.action, AuditEvent.Action.PUBLISH)
                self.assertEqual(event.state_before, WorkItem.State.APPROVED)
                self.assertEqual(event.state_after, WorkItem.State.PUBLISHED)

    def test_marks_and_report_cards_reject_the_steps_they_do_not_have_yet(self):
        for kind in (WorkItem.Kind.MARKS, WorkItem.Kind.REPORT_CARD):
            with self.subTest(kind=kind):
                item = self.draft(kind)
                with self.assertRaises(WorkflowError):
                    publish(item, self.coordinator)
                with self.assertRaises(WorkflowError):
                    approve(item, self.coordinator)
                item = submit(item, self.teacher)
                with self.assertRaises(WorkflowError):
                    publish(item, self.coordinator)
                with self.assertRaises(WorkflowError):
                    return_to_author(item, self.coordinator, "")
                item = return_to_author(item, self.coordinator, "One total does not add up.")
                with self.assertRaises(WorkflowError):
                    approve(item, self.coordinator)

    def test_a_draft_can_be_edited_and_that_edit_is_audited(self):
        item = self.draft(WorkItem.Kind.MARKS, title="Unit test 1")
        before = item.events.count()
        item = edit(item, self.teacher, {"title": "Unit test 1 marks for 7A Maths"})
        self.assertEqual(item.title, "Unit test 1 marks for 7A Maths")
        self.assertEqual(item.state, WorkItem.State.DRAFT)
        self.assertEqual(item.events.count(), before + 1)
        event = item.events.order_by("pk").last()
        self.assertEqual(event.action, AuditEvent.Action.EDIT)
        self.assertEqual(event.old_value["title"], "Unit test 1")
        self.assertEqual(event.new_value["title"], "Unit test 1 marks for 7A Maths")
        self.assertEqual(event.state_before, WorkItem.State.DRAFT)
        self.assertEqual(event.state_after, WorkItem.State.DRAFT)

    def _to_approved(self, kind):
        item = submit(self.draft(kind), self.teacher)
        return approve(item, self.coordinator)


class AttendanceCutoffTests(WorkflowCase):
    def test_teacher_can_edit_before_the_cutoff(self):
        with patch("workflow.services.timezone.now", return_value=at(10, 15)):
            item = submit(self.draft(WorkItem.Kind.ATTENDANCE, title="Monday register"), self.teacher)
            self.assertTrue(item.is_live)
            self.assertEqual(timezone.localtime(item.edit_until).hour, 11)
            self.assertEqual(timezone.localtime(item.edit_until).minute, 0)
            item = edit(item, self.teacher, {"title": "Monday register, late arrivals added"})
        self.assertEqual(item.title, "Monday register, late arrivals added")

    def test_after_the_cutoff_an_edit_is_rejected_and_a_correction_is_required(self):
        with patch("workflow.services.timezone.now", return_value=at(10, 15)):
            item = submit(self.draft(WorkItem.Kind.ATTENDANCE), self.teacher)
        with patch("workflow.services.timezone.now", return_value=at(11, 5)):
            with self.assertRaises(WorkflowError) as caught:
                edit(item, self.teacher, {"title": "Changed after the cutoff"})
            self.assertIn("correction", str(caught.exception).lower())
            with self.assertRaises(WorkflowError):
                request_correction(item, self.teacher, "")
            correction = request_correction(item, self.teacher, "Aisha was present, not absent.")
        item.refresh_from_db()
        self.assertEqual(item.title, "Test attendance")
        self.assertTrue(item.is_live)
        self.assertIsNone(item.superseded_at)
        self.assertEqual(correction.state, WorkItem.State.DRAFT)
        self.assertEqual(correction.supersedes_id, item.pk)
        self.assertEqual(correction.reason, "Aisha was present, not absent.")

    def test_a_register_submitted_after_the_cutoff_cannot_be_edited(self):
        with patch("workflow.services.timezone.now", return_value=at(11, 30)):
            item = submit(self.draft(WorkItem.Kind.ATTENDANCE), self.teacher)
            with self.assertRaises(WorkflowError):
                edit(item, self.teacher, {"title": "Still the same morning"})
            with self.assertRaises(WorkflowError) as caught:
                request_correction(item, self.teacher, "")
        self.assertIn("reason", str(caught.exception).lower())

    def test_correction_is_refused_while_the_register_can_still_be_edited(self):
        with patch("workflow.services.timezone.now", return_value=at(9, 0)):
            item = submit(self.draft(WorkItem.Kind.ATTENDANCE), self.teacher)
            with self.assertRaises(WorkflowError) as caught:
                request_correction(item, self.teacher, "Not needed yet.")
        self.assertIn("cutoff", str(caught.exception).lower())


class MarksScheduleTests(WorkflowCase):
    def test_a_future_release_is_not_live_until_the_time_has_passed(self):
        for kind in (WorkItem.Kind.MARKS, WorkItem.Kind.REPORT_CARD):
            with self.subTest(kind=kind):
                item = submit(self.draft(kind, title=f"Scheduled {kind}"), self.teacher)
                item = approve(item, self.coordinator)
                future = timezone.now() + timedelta(days=2)
                before = item.events.count()
                item = publish(item, self.coordinator, publish_at=future)
                self.assertEqual(item.state, WorkItem.State.APPROVED)
                self.assertFalse(item.is_live)
                self.assertEqual(item.events.count(), before + 1)
                scheduled = item.events.order_by("pk").last()
                self.assertEqual(scheduled.action, AuditEvent.Action.SCHEDULE)
                self.assertEqual(scheduled.state_before, WorkItem.State.APPROVED)
                self.assertEqual(scheduled.state_after, WorkItem.State.APPROVED)
                self.assertEqual(publish_due_items(now=future - timedelta(minutes=1)), [])
                item.refresh_from_db()
                self.assertFalse(item.is_live)
                published = publish_due_items(now=future)
                self.assertEqual([row.pk for row in published], [item.pk])
                item.refresh_from_db()
                self.assertTrue(item.is_live)
                self.assertEqual(item.state, WorkItem.State.PUBLISHED)
                self.assertIsNone(item.published_by_id)
                release = item.events.order_by("pk").last()
                self.assertEqual(release.action, AuditEvent.Action.PUBLISH)
                self.assertIsNone(release.actor_id)
                self.assertIn("chosen time", release.note)

    def test_command_uses_the_same_rule_and_is_not_scheduled_here(self):
        item = submit(self.draft(WorkItem.Kind.MARKS, title="Friday marks"), self.teacher)
        item = approve(item, self.coordinator)
        future = timezone.now() + timedelta(days=1)
        publish(item, self.coordinator, publish_at=future)
        with patch("workflow.services.timezone.now", return_value=future - timedelta(minutes=5)):
            call_command("publish_due_items")
        item.refresh_from_db()
        self.assertEqual(item.state, WorkItem.State.APPROVED)
        with patch("workflow.services.timezone.now", return_value=future):
            call_command("publish_due_items")
        item.refresh_from_db()
        self.assertTrue(item.is_live)


class CorrectionTests(WorkflowCase):
    def test_original_stays_live_until_the_correction_is_published(self):
        item = submit(self.draft(WorkItem.Kind.MARKS, title="Unit test 1 marks for 7A Maths"), self.teacher)
        item = approve(item, self.coordinator)
        item = publish(item, self.coordinator)
        self.assertTrue(item.is_live)
        correction = request_correction(item, self.teacher, "The total for roll 4 was wrong.")
        item.refresh_from_db()
        self.assertTrue(item.is_live)
        self.assertIsNone(item.superseded_at)
        self.assertEqual(correction.revision, 2)
        self.assertEqual(correction.supersedes_id, item.pk)
        self.assertEqual(correction.created_by, self.teacher)
        opened = item.events.order_by("pk").last()
        self.assertEqual(opened.action, AuditEvent.Action.CORRECTION)
        self.assertEqual(correction.events.count(), 1)
        correction = submit(correction, self.teacher)
        correction = approve(correction, self.coordinator)
        item.refresh_from_db()
        self.assertTrue(item.is_live)
        self.assertEqual(correction.state, WorkItem.State.APPROVED)
        correction = publish(correction, self.coordinator)
        item.refresh_from_db()
        self.assertTrue(correction.is_live)
        self.assertFalse(item.is_live)
        self.assertEqual(item.state, WorkItem.State.PUBLISHED)
        self.assertIsNotNone(item.superseded_at)
        self.assertTrue(WorkItem.objects.filter(pk=item.pk).exists())
        kept = item.events.order_by("pk").last()
        self.assertEqual(kept.action, AuditEvent.Action.SUPERSEDED)
        self.assertEqual(kept.state_before, WorkItem.State.PUBLISHED)
        self.assertEqual(kept.state_after, WorkItem.State.PUBLISHED)

    def test_a_second_correction_waits_until_the_first_one_is_finished(self):
        item = submit(self.draft(WorkItem.Kind.TIMETABLE), self.teacher)
        item = approve(item, self.coordinator)
        request_correction(item, self.teacher, "Room change.")
        with self.assertRaises(WorkflowError):
            request_correction(item, self.teacher, "Another room change.")

    def test_only_the_live_version_can_be_corrected(self):
        item = self.draft(WorkItem.Kind.MARKS)
        with self.assertRaises(WorkflowError):
            request_correction(item, self.teacher, "Too soon.")


class MakerCheckerTests(WorkflowCase):
    def test_the_submitter_cannot_approve_their_own_item(self):
        for kind in (WorkItem.Kind.TIMETABLE, WorkItem.Kind.MARKS, WorkItem.Kind.REPORT_CARD):
            with self.subTest(kind=kind):
                item = create_item(
                    actor=self.admin,
                    owner=self.admin,
                    school=self.school,
                    kind=kind,
                    title=f"Admin {kind}",
                    section=self.section,
                )
                if kind == WorkItem.Kind.TIMETABLE:
                    self._seed_timetable_slot(item)
                item = submit(item, self.admin)
                with self.assertRaises(WorkflowError) as caught:
                    approve(item, self.admin)
                self.assertIn("cannot approve", str(caught.exception).lower())
                item.refresh_from_db()
                self.assertEqual(item.state, WorkItem.State.SUBMITTED)
                item = approve(item, self.coordinator)
                if kind == WorkItem.Kind.TIMETABLE:
                    self.assertEqual(item.state, WorkItem.State.PUBLISHED)
                else:
                    self.assertEqual(item.state, WorkItem.State.APPROVED)

    def test_another_admin_can_approve_what_the_first_admin_submitted(self):
        item = create_item(
            actor=self.admin,
            owner=self.admin,
            school=self.school,
            kind=WorkItem.Kind.MARKS,
            title="Office marks",
        )
        item = submit(item, self.admin)
        item = approve(item, self.other_admin)
        self.assertEqual(item.state, WorkItem.State.APPROVED)
        self.assertNotEqual(item.approved_by_id, item.submitted_by_id)


class AuditTests(WorkflowCase):
    def test_an_event_is_written_for_create_and_cannot_be_changed_or_deleted(self):
        item = self.draft(WorkItem.Kind.MARKS)
        event = item.events.get()
        self.assertEqual(event.action, AuditEvent.Action.CREATE)
        self.assertEqual(event.actor, self.teacher)
        event.note = "rewrite history"
        with self.assertRaises(AuditImmutable):
            event.save()
        with self.assertRaises(AuditImmutable):
            event.delete()
        with self.assertRaises(AuditImmutable):
            AuditEvent.objects.filter(pk=event.pk).update(note="rewrite history")
        with self.assertRaises(AuditImmutable):
            AuditEvent.objects.all().delete()
        with self.assertRaises(AuditImmutable):
            AuditEvent.objects.bulk_update([event], ["note"])
        event.refresh_from_db()
        self.assertEqual(event.action, AuditEvent.Action.CREATE)
        self.assertNotEqual(event.note, "rewrite history")

    def test_admin_can_view_an_event_and_cannot_add_change_or_delete_it(self):
        event = self.draft(WorkItem.Kind.MARKS).events.get()
        platform = User(
            username="audit-admin",
            role=User.Role.PLATFORM_SUPERUSER,
            is_staff=True,
            must_change_password=False,
        )
        platform.set_password(PASSWORD)
        platform.save()
        modeladmin = AuditEventAdmin(AuditEvent, AdminSite())
        request = RequestFactory().get("/admin/workflow/auditevent/")
        request.user = platform
        self.assertFalse(modeladmin.has_add_permission(request))
        self.assertFalse(modeladmin.has_change_permission(request, event))
        self.assertFalse(modeladmin.has_delete_permission(request, event))
        self.assertTrue(modeladmin.has_view_permission(request, event))
        with self.assertRaises(PermissionDenied):
            modeladmin.save_model(request, event, None, True)
        with self.assertRaises(PermissionDenied):
            modeladmin.delete_model(request, event)
        with self.assertRaises(PermissionDenied):
            modeladmin.delete_queryset(request, AuditEvent.objects.all())
        self.assertEqual(AuditEvent.objects.count(), 1)


class ParentAccessTests(WorkflowCase):
    def test_a_parent_cannot_reach_a_workflow_page_or_service(self):
        item = self.draft(WorkItem.Kind.MARKS)
        self.client.force_login(self.parent)
        for url in (
            reverse("workflow_sandbox"),
            reverse("workflow_item", args=[item.pk]),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 403, url)
            self.assertContains(response, "You do not have access to that page.", status_code=403)
        posted = self.client.post(reverse("workflow_item", args=[item.pk]), {"action": "submit"})
        self.assertEqual(posted.status_code, 403)
        calls = (
            lambda: create_item(
                actor=self.parent,
                owner=self.teacher,
                school=self.school,
                kind=WorkItem.Kind.MARKS,
                title="Hidden",
            ),
            lambda: submit(item, self.parent),
            lambda: edit(item, self.parent, {"title": "Hidden"}),
            lambda: return_to_author(item, self.parent, "No"),
            lambda: approve(item, self.parent),
            lambda: publish(item, self.parent),
            lambda: request_correction(item, self.parent, "No"),
        )
        for call in calls:
            with self.assertRaises(PermissionDenied):
                call()
        item.refresh_from_db()
        self.assertEqual(item.state, WorkItem.State.DRAFT)

    def test_someone_from_another_school_cannot_act_on_the_item(self):
        other = open_school("Other School", "other")
        with tenant_context(other):
            outsider = make_user(other, "Other Admin", "other@school.test", User.Role.ADMIN)
        item = self.draft(WorkItem.Kind.TIMETABLE)
        with self.assertRaises(PermissionDenied):
            submit(item, outsider)
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(reverse("workflow_item", args=[item.pk])).status_code, 403)


@override_settings(DEBUG=True)
class SandboxTests(WorkflowCase):
    def test_admin_creates_an_item_and_submits_it_in_the_sandbox(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("workflow_sandbox"),
            {
                "kind": WorkItem.Kind.ATTENDANCE,
                "title": "Class 6A register for Monday",
                "section": self.section.pk,
                "owner": self.teacher.pk,
                "due_at": "",
            },
            follow=True,
        )
        self.assertPageContains(response, "Class 6A register for Monday")
        self.assertContains(response, "chip-later")
        self.assertContains(response, "Draft")
        self.assertContains(response, "Audit trail")
        self.assertContains(response, "Created")
        item = WorkItem.objects.get()
        self.assertEqual(item.created_by, self.teacher)
        # Teachers lose sandbox access entirely; admin (DEBUG) can still submit as office.
        self.client.force_login(self.teacher)
        self.assertEqual(self.client.get(reverse("workflow_item", args=[item.pk])).status_code, 403)
        self.client.force_login(self.admin)
        opened = self.client.get(reverse("workflow_item", args=[item.pk]))
        self.assertContains(opened, 'value="submit"')
        submitted = self.client.post(
            reverse("workflow_item", args=[item.pk]),
            {"action": "submit"},
            follow=True,
        )
        self.assertContains(submitted, "chip-ready")
        self.assertContains(submitted, "Published")
        self.assertContains(submitted, "Submitted")

    def test_a_teacher_cannot_open_the_sandbox_at_all(self):
        self.client.force_login(self.teacher)
        page = self.client.get(reverse("workflow_sandbox"))
        self.assertEqual(page.status_code, 403)
        rejected = self.client.post(
            reverse("workflow_sandbox"),
            {"kind": WorkItem.Kind.MARKS, "title": "Nope", "owner": self.teacher.pk},
        )
        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(WorkItem.objects.count(), 0)

    def test_the_submitter_is_not_offered_approve_and_a_coordinator_is(self):
        item = submit(self.draft(WorkItem.Kind.TIMETABLE, title="Class 6 A week"), self.teacher)
        # Sandbox UI is admin-only; maker-checker is enforced in the service layer.
        with self.assertRaises(PermissionDenied):
            approve(item, self.teacher)
        admin_item = create_item(
            actor=self.admin,
            owner=self.admin,
            school=self.school,
            kind=WorkItem.Kind.MARKS,
            title="Admin marks",
        )
        admin_item = submit(admin_item, self.admin)
        with self.assertRaises(WorkflowError):
            approve(admin_item, self.admin)
        done = approve(item, self.coordinator)
        self.assertEqual(done.state, WorkItem.State.PUBLISHED)
        self.assertEqual(done.approved_by_id, self.coordinator.pk)
        self.client.force_login(self.admin)
        review = self.client.get(admin_item.get_absolute_url())
        self.assertNotContains(review, 'value="approve"')

    def test_coordinator_home_does_not_link_the_sandbox(self):
        self.client.force_login(self.coordinator)
        home = self.client.get(reverse("home"))
        self.assertNotContains(home, "Open the workflow sandbox")
        self.assertContains(home, "Open corrections inbox")
        self.assertEqual(self.client.get(reverse("workflow_sandbox")).status_code, 403)

    def test_seed_adds_a_coordinator_without_changing_the_roll(self):
        reset_demo()
        seed_demo()
        sunrise = School.objects.get(slug="sunrise")
        self.assertEqual(User.objects.filter(role=User.Role.TEACHER, school=sunrise).count(), 6)
        coordinator = User.objects.get(school=sunrise, email="neha.kapoor@sampleschool.edu.in")
        self.assertEqual(coordinator.role, User.Role.COORDINATOR)
        self.assertEqual(coordinator.full_name, "Neha Kapoor")
        self.assertEqual(coordinator.username, "C552001")
        # Sign-in page must not show demo usernames or passwords.
        self.client.logout()
        self.client.defaults["HTTP_HOST"] = "sunrise.localhost"
        page = self.client.get(reverse("login"))
        self.assertNotContains(page, "C552001")
        self.assertNotContains(page, "Sample school logins")


class EdgeCaseTests(WorkflowCase):
    def test_invalid_transitions_are_refused(self):
        item = self.draft(WorkItem.Kind.MARKS)
        with self.assertRaises(WorkflowError):
            approve(item, self.coordinator)
        with self.assertRaises(WorkflowError):
            publish(item, self.coordinator)
        item = submit(item, self.teacher)
        with self.assertRaises(WorkflowError):
            submit(item, self.teacher)
        with self.assertRaises(WorkflowError):
            edit(item, self.teacher, {"title": "Marks changed after submit"})
        item = return_to_author(item, self.coordinator, "Check roll 4.")
        with self.assertRaises(WorkflowError):
            approve(item, self.coordinator)
        with self.assertRaises(WorkflowError):
            return_to_author(submit(self.draft(WorkItem.Kind.MARKS, title="Second marks"), self.teacher), self.coordinator, "   ")

    def test_a_return_needs_a_note(self):
        item = submit(self.draft(WorkItem.Kind.TIMETABLE), self.teacher)
        for note in ("", "   ", None):
            with self.subTest(note=note):
                with self.assertRaises(WorkflowError) as caught:
                    return_to_author(item, self.coordinator, note)
                self.assertIn("why", str(caught.exception).lower())
        item.refresh_from_db()
        self.assertEqual(item.state, WorkItem.State.SUBMITTED)

    def test_cutoff_boundary_and_a_late_night_submit(self):
        cutoff = rules.ATTENDANCE_EDIT_CUTOFF.strftime("%H:%M")
        with patch("workflow.services.timezone.now", return_value=at(10, 59, 59)):
            early = submit(self.draft(WorkItem.Kind.ATTENDANCE, title="Early register"), self.teacher)
            early = edit(early, self.teacher, {"title": "Early register, one name fixed"})
        self.assertEqual(early.title, "Early register, one name fixed")

        with patch("workflow.services.timezone.now", return_value=at(11, 0, 0)):
            on_time = submit(self.draft(WorkItem.Kind.ATTENDANCE, title="On the cutoff"), self.teacher)
            with self.assertRaises(WorkflowError) as caught:
                edit(on_time, self.teacher, {"title": "Changed at 11:00:00"})
        self.assertIn(cutoff, str(caught.exception))
        on_time.refresh_from_db()
        self.assertEqual(on_time.title, "On the cutoff")

        with patch("workflow.services.timezone.now", return_value=at(11, 0, 1)):
            late = submit(self.draft(WorkItem.Kind.ATTENDANCE, title="Just after"), self.teacher)
            with self.assertRaises(WorkflowError):
                edit(late, self.teacher, {"title": "Changed at 11:00:01"})

        with patch("workflow.services.timezone.now", return_value=at(23, 59, 59)):
            night = submit(self.draft(WorkItem.Kind.ATTENDANCE, title="Night register"), self.teacher)
            self.assertLess(night.edit_until, at(23, 59, 59))
            with self.assertRaises(WorkflowError):
                edit(night, self.teacher, {"title": "Changed before midnight"})
            correction = request_correction(night, self.teacher, "A name was missed after the cutoff.")
        self.assertEqual(correction.supersedes_id, night.pk)

    def test_publish_at_in_the_past_publishes_now_and_clearing_it_does_too(self):
        item = self._approved_marks()
        past = timezone.now() - timedelta(hours=2)
        item = publish(item, self.coordinator, publish_at=past)
        self.assertEqual(item.state, WorkItem.State.PUBLISHED)
        self.assertTrue(item.is_live)
        self.assertEqual(publish_due_items(now=timezone.now()), [])

        scheduled = self._approved_marks("Scheduled marks")
        future = timezone.now() + timedelta(days=3)
        scheduled = publish(scheduled, self.coordinator, publish_at=future)
        self.assertEqual(scheduled.state, WorkItem.State.APPROVED)
        scheduled = publish(scheduled, self.coordinator, publish_at=None)
        self.assertTrue(scheduled.is_live)
        self.assertIsNone(scheduled.publish_at)
        self.assertEqual(publish_due_items(now=future), [])
        self.assertEqual(publish_due_items(now=future), [])

    def test_publish_at_cannot_be_set_on_attendance(self):
        with patch("workflow.services.timezone.now", return_value=at(9, 0)):
            item = submit(self.draft(WorkItem.Kind.ATTENDANCE), self.teacher)
        future = timezone.now() + timedelta(days=1)
        with self.assertRaises(WorkflowError):
            publish(item, self.coordinator, publish_at=future)
        with self.assertRaises(WorkflowError):
            edit(item, self.teacher, {"publish_at": future})
        item.refresh_from_db()
        self.assertIsNone(item.publish_at)
        self.assertTrue(item.is_live)
        self.assertEqual(publish_due_items(now=future), [])

    def test_a_correction_of_a_correction_keeps_the_chain(self):
        first = submit(self.draft(WorkItem.Kind.MARKS, title="Chain marks"), self.teacher)
        first = publish(approve(first, self.coordinator), self.coordinator)
        first.content_type = ContentType.objects.get_for_model(self.section)
        first.object_id = self.section.pk
        first.save(update_fields=["content_type", "object_id", "updated_at"])
        second = request_correction(first, self.teacher, "First correction.")
        self.assertEqual(second.content_type_id, first.content_type_id)
        self.assertEqual(second.object_id, first.object_id)
        second = submit(second, self.teacher)
        second = publish(approve(second, self.coordinator), self.coordinator)
        with self.assertRaises(WorkflowError):
            request_correction(first, self.teacher, "The original is no longer live.")
        third = request_correction(second, self.teacher, "Second correction.")
        self.assertEqual(third.revision, 3)
        self.assertEqual(third.supersedes_id, second.pk)
        self.assertEqual(second.supersedes_id, first.pk)
        self.assertEqual(third.object_id, self.section.pk)
        self.assertTrue(WorkItem.objects.filter(pk=first.pk).exists())
        self.assertTrue(WorkItem.objects.filter(pk=second.pk).exists())
        third = publish(approve(submit(third, self.teacher), self.coordinator), self.coordinator)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNotNone(first.superseded_at)
        self.assertIsNotNone(second.superseded_at)
        self.assertTrue(third.is_live)
        # Sandbox detail pages are admin/DEBUG only; the chain is still on the models.
        self.assertEqual(third.revision, 3)
        self.assertEqual(third.supersedes_id, second.pk)
        self.assertEqual(second.supersedes_id, first.pk)
        self.client.force_login(self.teacher)
        self.assertEqual(self.client.get(third.get_absolute_url()).status_code, 403)

    def test_an_approved_correction_blocks_a_second_one(self):
        item = submit(self.draft(WorkItem.Kind.REPORT_CARD, title="Report"), self.teacher)
        item = publish(approve(item, self.coordinator), self.coordinator)
        correction = request_correction(item, self.teacher, "A grade was wrong.")
        correction = approve(submit(correction, self.teacher), self.coordinator)
        self.assertEqual(correction.state, WorkItem.State.APPROVED)
        with self.assertRaises(WorkflowError):
            request_correction(item, self.teacher, "Another grade was wrong.")

    def test_a_teacher_cannot_touch_another_teachers_item(self):
        other = make_teacher(self.school, "Rohan Mehta", "rohan@sampleschool.edu.in", "T-202").user
        item = self.draft(WorkItem.Kind.MARKS)
        for call in (
            lambda: submit(item, other),
            lambda: edit(item, other, {"title": "Taken over"}),
            lambda: request_correction(item, other, "Not yours"),
        ):
            with self.assertRaises(PermissionDenied):
                call()
        item.refresh_from_db()
        self.assertEqual(item.state, WorkItem.State.DRAFT)
        self.assertEqual(item.created_by, self.teacher)

    def test_a_parent_post_to_every_workflow_url_is_refused(self):
        item = self.draft(WorkItem.Kind.MARKS)
        self.client.force_login(self.parent)
        targets = (
            reverse("workflow_sandbox"),
            reverse("workflow_item", args=[item.pk]),
        )
        actions = ("submit", "edit", "return", "approve", "publish", "correct")
        for url in targets:
            self.assertEqual(self.client.get(url).status_code, 403)
            for action in actions:
                response = self.client.post(
                    url,
                    {"action": action, "title": "Nope", "note": "Nope", "reason": "Nope", "kind": "marks"},
                )
                self.assertEqual(response.status_code, 403, f"{action} {url}")
        item.refresh_from_db()
        self.assertEqual(item.state, WorkItem.State.DRAFT)
        self.assertEqual(WorkItem.objects.count(), 1)

    def test_a_hidden_action_is_refused_when_it_is_posted_anyway(self):
        item = submit(self.draft(WorkItem.Kind.MARKS, title="Hidden publish"), self.teacher)
        self.client.force_login(self.teacher)
        # Teachers cannot open the sandbox UI at all.
        self.assertEqual(self.client.get(item.get_absolute_url()).status_code, 403)
        refused = self.client.post(item.get_absolute_url(), {"action": "approve"})
        self.assertEqual(refused.status_code, 403)
        with self.assertRaises(PermissionDenied):
            approve(item, self.teacher)
        item.refresh_from_db()
        self.assertEqual(item.state, WorkItem.State.SUBMITTED)

    def test_a_failed_audit_write_rolls_the_change_back(self):
        item = self.draft(WorkItem.Kind.MARKS, title="Before the failure")
        with patch("workflow.services.AuditEvent.objects.create", side_effect=RuntimeError("audit down")):
            with self.assertRaises(RuntimeError):
                edit(item, self.teacher, {"title": "After the failure"})
        item.refresh_from_db()
        self.assertEqual(item.title, "Before the failure")
        self.assertEqual(item.events.count(), 1)
        self.assertEqual(item.events.get().action, AuditEvent.Action.CREATE)

    def test_actions_lock_the_row(self):
        item = self.draft(WorkItem.Kind.TIMETABLE)
        calls = []
        real = WorkItem.objects.select_for_update

        def spy(*args, **kwargs):
            calls.append(kwargs)
            return real(*args, **kwargs)

        with patch.object(WorkItem.objects, "select_for_update", spy):
            submit(item, self.teacher)
        self.assertTrue(calls)

    def test_views_do_not_set_state_or_decide_a_role(self):
        source = inspect.getsource(views)
        self.assertIsNone(__import__("re").search(r"\.state\s*=(?!=)", source))
        self.assertNotIn(".role", source)

    def _approved_marks(self, title="Past release"):
        return approve(submit(self.draft(WorkItem.Kind.MARKS, title=title), self.teacher), self.coordinator)


class TwoCorrectionsAtOnceTests(TransactionTestCase):
    def test_only_one_correction_is_created_when_two_requests_overlap(self):
        school = open_school(name="Lock School", slug="lockschool")
        with tenant_context(school):
            teacher = make_teacher(school, "Ananya Iyer", "ananya@sampleschool.edu.in", "T-201").user
            coordinator = make_user(school, "Neha Kapoor", "neha@sampleschool.edu.in", User.Role.COORDINATOR)
            section = make_section(school, "6", "A")
            item = create_item(
                actor=teacher,
                owner=teacher,
                school=school,
                kind=WorkItem.Kind.MARKS,
                title="Overlapping correction",
                section=section,
            )
            item = publish(approve(submit(item, teacher), coordinator), coordinator)
            barrier = threading.Barrier(2)
            results = []

            @closes_connection
            def run():
                close_old_connections()
                try:
                    with tenant_context(school):
                        barrier.wait(timeout=5)
                        correction = request_correction(item, teacher, "Same moment.")
                        results.append(("ok", correction.pk))
                except WorkflowError:
                    results.append(("blocked", None))
                except Exception:
                    results.append(("error", traceback.format_exc()))
                finally:
                    close_old_connections()

            threads = [threading.Thread(target=run), threading.Thread(target=run)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            self.assertFalse(any(row[0] == "error" for row in results), results)
            self.assertEqual(sorted(row[0] for row in results), ["blocked", "ok"])
            self.assertEqual(item.corrections.count(), 1)
