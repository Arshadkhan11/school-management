"""Phase 5: timetable models, clash rules, workflow, screens, tenant isolation."""

import threading
import traceback
from datetime import date, time

from django.core.exceptions import PermissionDenied
from django.db import close_old_connections
from django.test import TransactionTestCase
from django.urls import reverse

from school.models import (
    ParentLink,
    Period,
    SchoolSettings,
    Subject,
    TeacherSubject,
    TimetableSlot,
    User,
)
from school.tests.test_phase1 import (
    PASSWORD,
    OfficeCase,
    make_section,
    make_student,
    make_teacher,
    make_user,
    open_school,
)
from school.tests.threads import closes_connection
from school.tenancy import tenant_context
from school.timetable import (
    ensure_timetable_draft,
    find_clashes,
    live_timetable,
    pending_timetable_reviews,
    save_timetable_slots,
    teacher_week_slots,
    today_slots_for_section,
    today_slots_for_teacher,
    validate_slot_batch,
)
from workflow.models import AuditEvent, WorkItem
from workflow.services import WorkflowError, approve, request_correction, return_to_author, submit


def _period(school, number=1, name="Period 1", start=time(9, 0), end=time(9, 45), is_break=False):
    return Period.objects.create(
        school=school,
        number=number,
        name=name,
        start_time=start,
        end_time=end,
        is_break=is_break,
    )


def _subject(school, name="Mathematics", code="MATH"):
    return Subject.objects.create(school=school, name=name, code=code)


def _entry(weekday, period, subject, teacher):
    return {"weekday": weekday, "period": period, "subject": subject, "teacher": teacher}


class TimetableFixtures(OfficeCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        self.coordinator = make_user(
            self.school, "Neha Kapoor", "neha@sampleschool.edu.in", User.Role.COORDINATOR
        )
        self.teacher_a = make_teacher(self.school, "Rao Teacher", "rao@x.test", "T-RAO")
        self.teacher_b = make_teacher(self.school, "Mehta Teacher", "mehta@x.test", "T-MEH")
        self.section_a = make_section(self.school, "7", "A", self.teacher_a)
        self.section_b = make_section(self.school, "7", "B", self.teacher_b)
        self.p1 = _period(self.school, 1, "Period 1", time(9, 0), time(9, 45))
        self.p2 = _period(self.school, 2, "Period 2", time(9, 45), time(10, 30))
        self.lunch = _period(self.school, 3, "Lunch", time(10, 30), time(11, 0), is_break=True)
        self.math = _subject(self.school, "Mathematics", "MATH")
        self.eng = _subject(self.school, "English", "ENG")


class ClashAndRuleTests(TimetableFixtures):
    def test_teacher_clash_across_sections(self):
        draft_a = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft_a,
            self.admin,
            [_entry(0, self.p1, self.math, self.teacher_a)],
        )
        submit(draft_a, self.admin)
        approve(draft_a, self.coordinator)

        draft_b = ensure_timetable_draft(self.admin, self.section_b)
        with self.assertRaises(WorkflowError) as ctx:
            save_timetable_slots(
                draft_b,
                self.admin,
                [_entry(0, self.p1, self.eng, self.teacher_a)],
            )
        self.assertIn("Rao Teacher already teaches Class 7 A in Period 1 on Monday", str(ctx.exception))

    def test_section_clash_same_weekday_period(self):
        draft = ensure_timetable_draft(self.admin, self.section_a)
        errors = validate_slot_batch(
            self.school,
            self.section_a,
            [
                _entry(0, self.p1, self.math, self.teacher_a),
                _entry(0, self.p1, self.eng, self.teacher_b),
            ],
            exclude_item=draft,
        )
        self.assertTrue(any("cannot have two subjects" in e for e in errors))

    def test_break_cannot_hold_subject(self):
        messages = find_clashes(
            self.school,
            section=self.section_a,
            weekday=0,
            period=self.lunch,
            teacher=self.teacher_a,
        )
        self.assertEqual(messages, ["Lunch is a break and cannot hold a subject."])
        draft = ensure_timetable_draft(self.admin, self.section_a)
        with self.assertRaises(WorkflowError) as ctx:
            save_timetable_slots(
                draft,
                self.admin,
                [_entry(0, self.lunch, self.math, self.teacher_a)],
            )
        self.assertIn("break", str(ctx.exception).lower())

    def test_clash_against_pending_not_only_live(self):
        draft_a = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft_a,
            self.admin,
            [_entry(1, self.p1, self.math, self.teacher_a)],
        )
        submit(draft_a, self.admin)
        draft_b = ensure_timetable_draft(self.admin, self.section_b)
        with self.assertRaises(WorkflowError) as ctx:
            save_timetable_slots(
                draft_b,
                self.admin,
                [_entry(1, self.p1, self.eng, self.teacher_a)],
            )
        self.assertIn("already teaches", str(ctx.exception))


class WorkflowTimetableTests(TimetableFixtures):
    def test_maker_checker_submitter_cannot_approve(self):
        draft = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft,
            self.admin,
            [_entry(0, self.p1, self.math, self.teacher_a)],
        )
        item = submit(draft, self.admin)
        with self.assertRaises(WorkflowError) as ctx:
            approve(item, self.admin)
        self.assertIn("cannot approve", str(ctx.exception))
        published = approve(item, self.coordinator)
        self.assertEqual(published.state, WorkItem.State.PUBLISHED)
        self.assertIsNone(published.superseded_at)

    def test_revision_supersedes_on_approve(self):
        draft = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft,
            self.admin,
            [_entry(0, self.p1, self.math, self.teacher_a)],
        )
        submit(draft, self.admin)
        live = approve(draft, self.coordinator)
        self.assertEqual(live.revision, 1)

        correction = request_correction(live, self.admin, "Swap English into period 1")
        self.assertEqual(correction.revision, 2)
        self.assertEqual(correction.supersedes_id, live.pk)
        self.assertEqual(correction.timetable_slots.count(), 1)
        save_timetable_slots(
            correction,
            self.admin,
            [_entry(0, self.p1, self.eng, self.teacher_b)],
        )
        submit(correction, self.admin)
        new_live = approve(correction, self.coordinator)
        live.refresh_from_db()
        self.assertEqual(new_live.state, WorkItem.State.PUBLISHED)
        self.assertIsNotNone(live.superseded_at)
        self.assertEqual(live_timetable(self.section_a).pk, new_live.pk)
        self.assertEqual(new_live.timetable_slots.get().subject_id, self.eng.pk)

    def test_audit_events_for_create_submit_return_approve(self):
        draft = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft,
            self.admin,
            [_entry(0, self.p1, self.math, self.teacher_a)],
        )
        submit(draft, self.admin)
        return_to_author(draft, self.coordinator, "Fix Monday period 1")
        submit(draft, self.admin)
        approve(draft, self.coordinator)
        actions = list(
            AuditEvent.objects.filter(item=draft).order_by("pk").values_list("action", flat=True)
        )
        self.assertIn(AuditEvent.Action.CREATE, actions)
        self.assertIn(AuditEvent.Action.EDIT, actions)
        self.assertIn(AuditEvent.Action.SUBMIT, actions)
        self.assertIn(AuditEvent.Action.RETURN, actions)
        self.assertIn(AuditEvent.Action.APPROVE, actions)


class TenantIsolationTests(TimetableFixtures):
    def test_other_school_slots_do_not_clash(self):
        draft = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft,
            self.admin,
            [_entry(0, self.p1, self.math, self.teacher_a)],
        )
        submit(draft, self.admin)
        approve(draft, self.coordinator)

        other = open_school("Other School", "other")
        with tenant_context(other):
            SchoolSettings.objects.get_or_create(school=other)
            other_admin = make_user(other, "Other Admin", "oa@other.test", User.Role.ADMIN)
            other_coord = make_user(other, "Other Coord", "oc@other.test", User.Role.COORDINATOR)
            other_teacher = make_teacher(other, "Other Rao", "or@other.test", "T-O")
            other_section = make_section(other, "7", "A", other_teacher)
            op = _period(other, 1, "Period 1", time(9, 0), time(9, 45))
            osbj = _subject(other, "Mathematics", "MATH")
            other_draft = ensure_timetable_draft(other_admin, other_section)
            save_timetable_slots(
                other_draft,
                other_admin,
                [_entry(0, op, osbj, other_teacher)],
            )
            submit(other_draft, other_admin)
            approve(other_draft, other_coord)
            self.assertEqual(TimetableSlot.objects.filter(school=other).count(), 1)

        with tenant_context(self.school):
            self.assertEqual(TimetableSlot.objects.count(), 1)
        self.assertEqual(TimetableSlot.unscoped.filter(school=self.school).count(), 1)
        self.assertEqual(TimetableSlot.unscoped.filter(school=other).count(), 1)
        # Clash check stays inside one school — school B's live slot is invisible here.
        draft2 = ensure_timetable_draft(self.admin, self.section_b)
        save_timetable_slots(
            draft2,
            self.admin,
            [_entry(0, self.p1, self.eng, self.teacher_b)],
        )


class ScreenAccessTests(TimetableFixtures):
    def test_admin_periods_and_section_grid(self):
        response = self.client.get(reverse("timetable_periods"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Period 1")
        response = self.client.get(reverse("timetable_section", args=[self.section_a.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Weekly grid")

    def test_coordinator_review_queue(self):
        draft = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft,
            self.admin,
            [_entry(0, self.p1, self.math, self.teacher_a)],
        )
        submit(draft, self.admin)
        self.client.force_login(self.coordinator)
        response = self.client.get(reverse("timetable_review"))
        self.assertContains(response, self.section_a.label)
        response = self.client.post(
            reverse("timetable_review"),
            {"item": draft.pk, "action": "approve"},
        )
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(draft.state, WorkItem.State.PUBLISHED)

    def test_teacher_mine_and_today(self):
        draft = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft,
            self.admin,
            [_entry(date.today().weekday() % 6, self.p1, self.math, self.teacher_a)],
        )
        submit(draft, self.admin)
        approve(draft, self.coordinator)
        self.client.force_login(self.teacher_a.user)
        response = self.client.get(reverse("timetable_mine"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "My timetable")
        self.assertContains(response, "MATH")

    def test_parent_child_timetable_read_only(self):
        student = make_student(self.school, self.section_a, "Aisha", "ADM-1")
        parent = make_user(self.school, "Parent One", "parent@x.test", User.Role.PARENT)
        ParentLink.objects.create(school=self.school, parent=parent, student=student)
        draft = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft,
            self.admin,
            [_entry(0, self.p1, self.math, self.teacher_a)],
        )
        submit(draft, self.admin)
        approve(draft, self.coordinator)
        self.client.force_login(parent)
        response = self.client.get(reverse("timetable_child"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Aisha")
        self.assertContains(response, "MATH")
        self.assertNotContains(response, "Save draft")

    def test_teacher_cannot_open_periods_setup(self):
        self.client.force_login(self.teacher_a.user)
        response = self.client.get(reverse("timetable_periods"))
        self.assertEqual(response.status_code, 403)

    def test_parent_cannot_open_review(self):
        parent = make_user(self.school, "Parent Two", "p2@x.test", User.Role.PARENT)
        self.client.force_login(parent)
        response = self.client.get(reverse("timetable_review"))
        self.assertEqual(response.status_code, 403)

    def test_management_office_print(self):
        management = make_user(self.school, "Mgmt", "mgmt@x.test", User.Role.MANAGEMENT)
        draft = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft,
            self.admin,
            [_entry(0, self.p1, self.math, self.teacher_a)],
        )
        submit(draft, self.admin)
        approve(draft, self.coordinator)
        self.client.force_login(management)
        response = self.client.get(reverse("timetable_office"))
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse("timetable_print_class", args=[self.section_a.pk]))
        self.assertContains(response, "MATH")
        response = self.client.get(reverse("timetable_print_teacher", args=[self.teacher_a.pk]))
        self.assertContains(response, "MATH")

    def test_attendance_shows_today_periods_context(self):
        student = make_student(self.school, self.section_a, "Aisha", "ADM-2")
        weekday = date.today().weekday()
        if weekday > 5:
            weekday = 0
        draft = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft,
            self.admin,
            [_entry(weekday, self.p1, self.math, self.teacher_a)],
        )
        submit(draft, self.admin)
        approve(draft, self.coordinator)
        self.client.force_login(self.teacher_a.user)
        # Force a working weekday slot for today via helper view of timetable context
        view = today_slots_for_section(self.section_a, date.today())
        if not view["no_school"]:
            response = self.client.get(reverse("attendance_section", args=[self.section_a.pk]))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Today's periods")
            self.assertContains(response, "For context only")


class ModelTests(TimetableFixtures):
    def test_unique_period_and_subject_per_school(self):
        with self.assertRaises(Exception):
            _period(self.school, 1, "Dup")
        with self.assertRaises(Exception):
            _subject(self.school, "Maths", "MATH")

    def test_teacher_subject_link(self):
        link = TeacherSubject.objects.create(
            school=self.school, teacher=self.teacher_a, subject=self.math
        )
        self.assertEqual(str(link), f"{self.teacher_a} · {self.math}")

    def test_today_no_school_label(self):
        sunday = date(2026, 11, 22)
        view = today_slots_for_teacher(self.teacher_a, sunday)
        self.assertTrue(view["no_school"])
        self.assertEqual(view["label"], "Weekly off")


class VerificationProofTests(TimetableFixtures):
    """Explicit proofs for Phase 5 verification checklist."""

    def test_admin_cannot_approve_own_submitted_timetable(self):
        """(a) Same user cannot submit and approve, even as admin."""
        draft = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft, self.admin, [_entry(0, self.p1, self.math, self.teacher_a)]
        )
        item = submit(draft, self.admin)
        with self.assertRaises(WorkflowError) as ctx:
            approve(item, self.admin)
        self.assertIn("cannot approve", str(ctx.exception).lower())
        item.refresh_from_db()
        self.assertEqual(item.state, WorkItem.State.SUBMITTED)
        published = approve(item, self.coordinator)
        self.assertEqual(published.state, WorkItem.State.PUBLISHED)

    def test_teacher_clash_against_submitted_version(self):
        """(b) Clash against submitted-but-not-approved."""
        draft_a = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft_a, self.admin, [_entry(2, self.p1, self.math, self.teacher_a)]
        )
        draft_a = submit(draft_a, self.admin)
        self.assertEqual(draft_a.state, WorkItem.State.SUBMITTED)
        draft_b = ensure_timetable_draft(self.admin, self.section_b)
        with self.assertRaises(WorkflowError) as ctx:
            save_timetable_slots(
                draft_b, self.admin, [_entry(2, self.p1, self.eng, self.teacher_a)]
            )
        self.assertIn("already teaches", str(ctx.exception))

    def test_teacher_clash_against_live_version(self):
        """(b) Clash against live published version."""
        draft_a = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft_a, self.admin, [_entry(3, self.p2, self.math, self.teacher_a)]
        )
        submit(draft_a, self.admin)
        approve(draft_a, self.coordinator)
        self.assertEqual(live_timetable(self.section_a).state, WorkItem.State.PUBLISHED)
        draft_b = ensure_timetable_draft(self.admin, self.section_b)
        with self.assertRaises(WorkflowError) as ctx:
            save_timetable_slots(
                draft_b, self.admin, [_entry(3, self.p2, self.eng, self.teacher_a)]
            )
        self.assertIn("already teaches", str(ctx.exception))

    def test_school_b_never_sees_school_a_in_clash_screens_or_review(self):
        """(c) School A teacher/section/slots never appear in school B."""
        draft = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft, self.admin, [_entry(0, self.p1, self.math, self.teacher_a)]
        )
        submit(draft, self.admin)

        other = open_school("Verify Other", "verifyother")
        with tenant_context(other):
            SchoolSettings.objects.get_or_create(school=other)
            other_admin = make_user(other, "OA", "oa@verify.test", User.Role.ADMIN)
            other_coord = make_user(other, "OC", "oc@verify.test", User.Role.COORDINATOR)
            other_teacher = make_teacher(other, "OB Teacher", "ob@verify.test", "T-OB")
            other_section = make_section(other, "8", "Z", other_teacher)
            op = _period(other, 1, "Period 1", time(9, 0), time(9, 45))
            osbj = _subject(other, "Mathematics", "MATH")
            # Same weekday/period shape — must not clash with school A.
            other_draft = ensure_timetable_draft(other_admin, other_section)
            save_timetable_slots(
                other_draft, other_admin, [_entry(0, op, osbj, other_teacher)]
            )
            # Review queue for school B must not list school A's submitted item.
            pending = list(pending_timetable_reviews(other))
            self.assertEqual(pending, [])
            self.client.defaults["HTTP_HOST"] = "verifyother.localhost"
            self.client.force_login(other_coord)
            review = self.client.get(reverse("timetable_review"))
            self.assertEqual(review.status_code, 200)
            self.assertNotContains(review, f"/timetable/section/{self.section_a.pk}/")
            self.assertNotContains(review, "Rao Teacher")
            hub = self.client.get(reverse("timetable"))
            self.assertContains(hub, other_section.label)
            self.assertNotContains(hub, f"/timetable/section/{self.section_a.pk}/")
            # Section pk from school A is not found on school B host.
            foreign = self.client.get(reverse("timetable_section", args=[self.section_a.pk]))
            self.assertEqual(foreign.status_code, 404)

        # Restore host for other tests in this process.
        self.client.defaults["HTTP_HOST"] = "sample.localhost"
        self.client.force_login(self.admin)

    def test_parent_sees_only_own_child_other_parent_gets_404(self):
        """(d) Parent sees own child; other-class parent cannot request that child."""
        student_a = make_student(self.school, self.section_a, "Aisha Own", "ADM-OWN")
        student_b = make_student(self.school, self.section_b, "Bina Other", "ADM-OTH")
        parent_a = make_user(self.school, "Parent A", "pa@x.test", User.Role.PARENT)
        parent_b = make_user(self.school, "Parent B", "pb@x.test", User.Role.PARENT)
        ParentLink.objects.create(school=self.school, parent=parent_a, student=student_a)
        ParentLink.objects.create(school=self.school, parent=parent_b, student=student_b)
        draft = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft, self.admin, [_entry(0, self.p1, self.math, self.teacher_a)]
        )
        submit(draft, self.admin)
        approve(draft, self.coordinator)

        self.client.force_login(parent_a)
        own = self.client.get(reverse("timetable_child"))
        self.assertEqual(own.status_code, 200)
        self.assertContains(own, "Aisha Own")
        self.assertContains(own, "MATH")
        self.assertNotContains(own, "Bina Other")

        self.client.force_login(parent_b)
        denied = self.client.get(reverse("timetable_child"), {"child": student_a.pk})
        self.assertEqual(denied.status_code, 404)
        own_b = self.client.get(reverse("timetable_child"))
        self.assertEqual(own_b.status_code, 200)
        self.assertContains(own_b, "Bina Other")
        self.assertNotContains(own_b, "Aisha Own")
        self.assertNotContains(own_b, "MATH")

    def test_teacher_mine_is_only_own_teaching_load(self):
        """(e) Teacher mine shows only their slots; cannot open office teacher print."""
        draft_a = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft_a, self.admin, [_entry(0, self.p1, self.math, self.teacher_a)]
        )
        submit(draft_a, self.admin)
        approve(draft_a, self.coordinator)
        draft_b = ensure_timetable_draft(self.admin, self.section_b)
        save_timetable_slots(
            draft_b, self.admin, [_entry(1, self.p1, self.eng, self.teacher_b)]
        )
        submit(draft_b, self.admin)
        approve(draft_b, self.coordinator)

        self.client.force_login(self.teacher_a.user)
        mine = self.client.get(reverse("timetable_mine"))
        self.assertEqual(mine.status_code, 200)
        self.assertContains(mine, "MATH")
        self.assertNotContains(mine, "ENG")
        self.assertNotContains(mine, "Mehta Teacher")
        # There is no other-teacher mine URL; office print of another teacher is forbidden.
        self.assertEqual(
            self.client.get(reverse("timetable_print_teacher", args=[self.teacher_b.pk])).status_code,
            403,
        )
        own_slots = teacher_week_slots(self.teacher_a)
        self.assertTrue(all(s.teacher_id == self.teacher_a.pk for s in own_slots))
        self.assertFalse(any(s.teacher_id == self.teacher_b.pk for s in own_slots))

    def test_published_edit_creates_superseding_revision_kept_in_history(self):
        """(g) New revision supersedes; old stays in history."""
        draft = ensure_timetable_draft(self.admin, self.section_a)
        save_timetable_slots(
            draft, self.admin, [_entry(0, self.p1, self.math, self.teacher_a)]
        )
        submit(draft, self.admin)
        live_v1 = approve(draft, self.coordinator)
        old_pk = live_v1.pk
        correction = request_correction(live_v1, self.admin, "Swap teacher on Monday")
        self.assertEqual(correction.revision, live_v1.revision + 1)
        self.assertEqual(correction.supersedes_id, old_pk)
        save_timetable_slots(
            correction, self.admin, [_entry(0, self.p1, self.eng, self.teacher_b)]
        )
        submit(correction, self.admin)
        live_v2 = approve(correction, self.coordinator)
        live_v1.refresh_from_db()
        self.assertEqual(live_timetable(self.section_a).pk, live_v2.pk)
        self.assertIsNotNone(live_v1.superseded_at)
        self.assertTrue(WorkItem.objects.filter(pk=old_pk).exists())
        self.assertEqual(WorkItem.objects.get(pk=old_pk).state, WorkItem.State.PUBLISHED)
        self.assertEqual(AuditEvent.objects.filter(item_id=old_pk).count() >= 1, True)


class ConcurrentApproveTests(TransactionTestCase):
    """(f) Two simultaneous approvals yield one live version."""

    def test_two_concurrent_approves_create_one_live_version_only(self):
        school = open_school(name="Race School", slug="raceschool")
        with tenant_context(school):
            SchoolSettings.objects.get_or_create(school=school)
            admin = make_user(school, "Admin Race", "ar@race.test", User.Role.ADMIN)
            coord1 = make_user(school, "Coord One", "c1@race.test", User.Role.COORDINATOR)
            coord2 = make_user(school, "Coord Two", "c2@race.test", User.Role.COORDINATOR)
            teacher = make_teacher(school, "Race Teacher", "rt@race.test", "T-R")
            section = make_section(school, "6", "A", teacher)
            period = _period(school, 1, "Period 1", time(9, 0), time(9, 45))
            subject = _subject(school, "Mathematics", "MATH")
            draft = ensure_timetable_draft(admin, section)
            save_timetable_slots(
                draft, admin, [_entry(0, period, subject, teacher)]
            )
            item = submit(draft, admin)
            item_id = item.pk
            barrier = threading.Barrier(2)
            results = []
            results_lock = threading.Lock()

            @closes_connection
            def run(actor):
                close_old_connections()
                try:
                    with tenant_context(school):
                        barrier.wait(timeout=5)
                        # Overlap both approve() calls; pk-only so threads do not share ORM state.
                        approve(WorkItem(pk=item_id), actor)
                        with results_lock:
                            results.append(("ok", actor.pk))
                except (WorkflowError, PermissionDenied) as exc:
                    with results_lock:
                        results.append(("blocked", str(exc)))
                except Exception:
                    with results_lock:
                        results.append(("error", traceback.format_exc()))
                finally:
                    close_old_connections()

            threads = [
                threading.Thread(target=run, args=(coord1,)),
                threading.Thread(target=run, args=(coord2,)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)

            self.assertFalse(any(row[0] == "error" for row in results), results)
            self.assertEqual(sorted(row[0] for row in results), ["blocked", "ok"])
            item.refresh_from_db()
            self.assertEqual(item.state, WorkItem.State.PUBLISHED)
            self.assertIsNone(item.superseded_at)
            live_count = WorkItem.objects.filter(
                school=school,
                kind=WorkItem.Kind.TIMETABLE,
                section=section,
                state=WorkItem.State.PUBLISHED,
                superseded_at__isnull=True,
            ).count()
            self.assertEqual(live_count, 1)
