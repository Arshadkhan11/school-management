import html
from datetime import datetime, timedelta
from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from school.models import School, User
from school.seed import reset_demo, seed_demo
from school.tenancy import tenant_context
from school.tests.test_phase1 import make_section, make_teacher, make_user, open_school
from workflow import rules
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


def at(hour, minute=0, day=4):
    moment = datetime(2026, 11, day, hour, minute)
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

    def draft(self, kind, owner=None, title=None):
        owner = owner or self.teacher
        return create_item(
            actor=owner,
            owner=owner,
            school=self.school,
            kind=kind,
            title=title or f"Test {kind}",
            section=self.section,
        )

class RulesTests(WorkflowCase):
    def test_rules_name_every_kind(self):
        self.assertEqual(set(WorkItem.Kind.values), rules.ALL_KINDS)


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
        platform.set_password("Demo-school-2026")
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


class SandboxTests(WorkflowCase):
    def test_admin_creates_an_item_and_the_owner_submits_it(self):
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
        self.client.force_login(self.teacher)
        opened = self.client.get(reverse("workflow_item", args=[item.pk]))
        self.assertContains(opened, 'value="submit"')
        self.assertNotContains(opened, 'value="approve"')
        submitted = self.client.post(
            reverse("workflow_item", args=[item.pk]),
            {"action": "submit"},
            follow=True,
        )
        self.assertContains(submitted, "chip-ready")
        self.assertContains(submitted, "Published")
        self.assertContains(submitted, "Ananya Iyer")
        self.assertContains(submitted, "Submitted")

    def test_a_teacher_does_not_see_the_create_form_and_cannot_post_one(self):
        self.client.force_login(self.teacher)
        page = self.client.get(reverse("workflow_sandbox"))
        self.assertContains(page, "No test items yet")
        self.assertNotContains(page, "Create test item")
        rejected = self.client.post(
            reverse("workflow_sandbox"),
            {"kind": WorkItem.Kind.MARKS, "title": "Nope", "owner": self.teacher.pk},
        )
        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(WorkItem.objects.count(), 0)

    def test_the_submitter_is_not_offered_approve_and_a_coordinator_is(self):
        item = submit(self.draft(WorkItem.Kind.TIMETABLE, title="Class 6 A week"), self.teacher)
        self.client.force_login(self.teacher)
        own = self.client.get(item.get_absolute_url())
        self.assertNotContains(own, 'value="approve"')
        self.client.force_login(self.admin)
        admin_item = create_item(
            actor=self.admin,
            owner=self.admin,
            school=self.school,
            kind=WorkItem.Kind.MARKS,
            title="Admin marks",
        )
        admin_item = submit(admin_item, self.admin)
        self.client.force_login(self.admin)
        blocked = self.client.get(admin_item.get_absolute_url())
        self.assertNotContains(blocked, 'value="approve"')
        self.client.force_login(self.coordinator)
        review = self.client.get(item.get_absolute_url())
        self.assertContains(review, 'value="approve"')
        self.assertContains(review, "chip-attention")
        self.assertContains(review, "Submitted")
        done = self.client.post(item.get_absolute_url(), {"action": "approve"}, follow=True)
        self.assertContains(done, "chip-ready")
        self.assertContains(done, "Published")
        self.assertContains(done, "Neha Kapoor")

    def test_coordinator_home_opens_the_sandbox(self):
        self.client.force_login(self.coordinator)
        home = self.client.get(reverse("home"))
        self.assertContains(home, "Open the workflow sandbox")
        self.assertContains(home, reverse("workflow_sandbox"))

    def test_seed_adds_a_coordinator_without_changing_the_roll(self):
        reset_demo()
        seed_demo()
        sunrise = School.objects.get(slug="sunrise")
        self.assertEqual(User.objects.filter(role=User.Role.TEACHER, school=sunrise).count(), 6)
        coordinator = User.objects.get(school=sunrise, email="neha.kapoor@sampleschool.edu.in")
        self.assertEqual(coordinator.role, User.Role.COORDINATOR)
        self.assertEqual(coordinator.full_name, "Neha Kapoor")
        self.client.logout()
        self.client.defaults["HTTP_HOST"] = "sunrise.localhost"
        page = self.client.get(reverse("login"))
        self.assertContains(page, "C552001")
