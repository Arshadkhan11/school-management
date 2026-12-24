"""Phase 6: marks, grade bands, report cards, release, tenant isolation."""

import threading
import traceback
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.db import close_old_connections
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from school.marks import (
    approved_or_live_marks_sheet,
    assert_marks_ready_to_submit,
    can_enter_marks,
    ensure_default_grade_scale,
    ensure_marks_draft,
    ensure_report_card_draft,
    grade_for_percent,
    live_report_card,
    parents_may_see_report_cards,
    save_mark_entries,
    set_release_schedule,
    visible_report_cards_for_parent,
    weighted_total_for_student,
)
from school.models import (
    Exam,
    ExamSubject,
    MarkEntry,
    ParentLink,
    Period,
    SchoolSettings,
    Subject,
    TeacherSubject,
    TimetableSlot,
    User,
)
from school.tests.threads import closes_connection
from school.tenancy import tenant_context
from school.tests.test_phase1 import (
    PASSWORD,
    OfficeCase,
    make_section,
    make_student,
    make_teacher,
    make_user,
    open_school,
)
from school.timetable import ensure_timetable_draft, save_timetable_slots
from workflow.models import AuditEvent, WorkItem
from workflow.services import (
    WorkflowError,
    approve,
    publish,
    request_correction,
    return_to_author,
    submit,
)


def _subject(school, name="Mathematics", code="MATH"):
    return Subject.objects.create(school=school, name=name, code=code)


def _exam(school, name="Unit Test 1", term="1", year="2025-26", weight="10"):
    return Exam.objects.create(
        school=school,
        academic_year=year,
        name=name,
        term=term,
        weight=Decimal(weight),
    )


class MarksFixtures(OfficeCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.get_or_create(school=self.school)
        ensure_default_grade_scale(self.school)
        self.coordinator = make_user(
            self.school, "Neha Kapoor", "neha@sampleschool.edu.in", User.Role.COORDINATOR
        )
        self.teacher = make_teacher(self.school, "Rao Teacher", "rao@x.test", "T-RAO")
        self.other_teacher = make_teacher(self.school, "Mehta Teacher", "mehta@x.test", "T-MEH")
        self.section = make_section(self.school, "7", "A", self.teacher)
        self.other_section = make_section(self.school, "7", "B", self.other_teacher)
        self.math = _subject(self.school, "Mathematics", "MATH")
        self.eng = _subject(self.school, "English", "ENG")
        TeacherSubject.objects.create(school=self.school, teacher=self.teacher, subject=self.math)
        TeacherSubject.objects.create(
            school=self.school, teacher=self.other_teacher, subject=self.eng
        )
        self.exam = _exam(self.school)
        ExamSubject.objects.create(
            school=self.school, exam=self.exam, subject=self.math, max_marks=Decimal("100")
        )
        ExamSubject.objects.create(
            school=self.school, exam=self.exam, subject=self.eng, max_marks=Decimal("50")
        )
        self.aisha = make_student(self.school, self.section, "Aisha Rahman", "2401", "1")
        self.vihaan = make_student(self.school, self.section, "Vihaan Shah", "2402", "2")
        self.parent = make_user(
            self.school, "Meera Kulkarni", "meera@sampleschool.edu.in", User.Role.PARENT
        )
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.aisha)
        # Publish a timetable so subject teacher assignment resolves via slots.
        self._publish_timetable()

    def _publish_timetable(self):
        period = Period.objects.create(
            school=self.school,
            number=1,
            name="Period 1",
            start_time="09:00",
            end_time="09:45",
        )
        draft = ensure_timetable_draft(self.admin, self.section)
        save_timetable_slots(
            draft,
            self.admin,
            [
                {
                    "weekday": 0,
                    "period": period,
                    "subject": self.math,
                    "teacher": self.teacher,
                }
            ],
        )
        submit(draft, self.admin)
        approve(draft, self.coordinator)

    def _fill_and_submit(self, actor=None, scores=None):
        actor = actor or self.teacher.user
        item = ensure_marks_draft(actor, self.exam, self.math, self.section)
        scores = scores or {self.aisha.pk: "80", self.vihaan.pk: "70"}
        rows = []
        for student in (self.aisha, self.vihaan):
            raw = scores.get(student.pk, "0")
            if raw == "absent":
                rows.append({"student": student, "status": MarkEntry.Status.ABSENT, "marks": None})
            elif raw == "exempt":
                rows.append({"student": student, "status": MarkEntry.Status.EXEMPT, "marks": None})
            else:
                rows.append(
                    {
                        "student": student,
                        "status": MarkEntry.Status.SCORED,
                        "marks": Decimal(raw),
                    }
                )
        item = save_mark_entries(item, actor, rows)
        return submit(item, actor)


class ValidationAndTeacherRuleTests(MarksFixtures):
    def test_marks_cannot_exceed_max_or_be_negative(self):
        item = ensure_marks_draft(self.teacher.user, self.exam, self.math, self.section)
        with self.assertRaises(WorkflowError):
            save_mark_entries(
                item,
                self.teacher.user,
                [
                    {"student": self.aisha, "status": "scored", "marks": Decimal("101")},
                    {"student": self.vihaan, "status": "scored", "marks": Decimal("10")},
                ],
            )
        with self.assertRaises(WorkflowError):
            save_mark_entries(
                item,
                self.teacher.user,
                [
                    {"student": self.aisha, "status": "scored", "marks": Decimal("-1")},
                    {"student": self.vihaan, "status": "scored", "marks": Decimal("10")},
                ],
            )

    def test_only_assigned_teacher_can_enter(self):
        self.assertTrue(can_enter_marks(self.teacher.user, self.section, self.math))
        self.assertFalse(can_enter_marks(self.other_teacher.user, self.section, self.math))
        with self.assertRaises(PermissionDenied):
            ensure_marks_draft(self.other_teacher.user, self.exam, self.math, self.section)

    def test_absent_is_not_zero(self):
        item = self._fill_and_submit(
            scores={self.aisha.pk: "absent", self.vihaan.pk: "0"}
        )
        entries = {e.student_id: e for e in item.mark_entries.all()}
        self.assertEqual(entries[self.aisha.pk].status, MarkEntry.Status.ABSENT)
        self.assertIsNone(entries[self.aisha.pk].marks)
        self.assertEqual(entries[self.vihaan.pk].status, MarkEntry.Status.SCORED)
        self.assertEqual(entries[self.vihaan.pk].marks, Decimal("0.00"))


class WorkflowMarksTests(MarksFixtures):
    def test_maker_checker_and_lock_after_submit(self):
        item = self._fill_and_submit()
        self.assertEqual(item.state, WorkItem.State.SUBMITTED)
        with self.assertRaises(WorkflowError):
            save_mark_entries(
                item,
                self.teacher.user,
                [
                    {"student": self.aisha, "status": "scored", "marks": Decimal("90")},
                    {"student": self.vihaan, "status": "scored", "marks": Decimal("70")},
                ],
            )
        with self.assertRaises(PermissionDenied):
            approve(item, self.teacher.user)
        item = approve(item, self.coordinator)
        self.assertEqual(item.state, WorkItem.State.APPROVED)
        item = publish(item, self.admin)
        self.assertTrue(item.is_live)

    def test_return_requires_reason_and_audits(self):
        item = self._fill_and_submit()
        with self.assertRaises(WorkflowError):
            return_to_author(item, self.coordinator, "")
        item = return_to_author(item, self.coordinator, "Check Vihaan's total.")
        self.assertEqual(item.state, WorkItem.State.RETURNED)
        event = item.events.order_by("pk").last()
        self.assertEqual(event.action, AuditEvent.Action.RETURN)
        self.assertIn("Vihaan", event.note)

    def test_correction_revision_and_audit_values(self):
        item = self._fill_and_submit()
        item = approve(item, self.coordinator)
        item = publish(item, self.admin)
        correction = request_correction(item, self.teacher.user, "Wrong entry for Aisha")
        self.assertEqual(correction.revision, item.revision + 1)
        self.assertEqual(correction.mark_entries.count(), 2)
        correction = save_mark_entries(
            correction,
            self.teacher.user,
            [
                {"student": self.aisha, "status": "scored", "marks": Decimal("85")},
                {"student": self.vihaan, "status": "scored", "marks": Decimal("70")},
            ],
        )
        edit_event = correction.events.filter(action=AuditEvent.Action.EDIT).order_by("pk").last()
        self.assertIsNotNone(edit_event.old_value.get("marks"))
        self.assertIsNotNone(edit_event.new_value.get("marks"))
        correction = submit(correction, self.teacher.user)
        correction = approve(correction, self.coordinator)
        correction = publish(correction, self.admin)
        item.refresh_from_db()
        self.assertIsNotNone(item.superseded_at)
        self.assertTrue(correction.is_live)

    def test_weighted_total_and_grade(self):
        # Isolate from the fixture exam so weights are only these two.
        self.exam.archived_at = timezone.now()
        self.exam.save(update_fields=["archived_at"])
        ut = _exam(self.school, "Weighted UT", term="1", weight="10")
        mid = _exam(self.school, "Weighted Mid", term="1", weight="20")
        for exam in (ut, mid):
            ExamSubject.objects.create(
                school=self.school, exam=exam, subject=self.math, max_marks=Decimal("100")
            )
        ut_item = ensure_marks_draft(self.teacher.user, ut, self.math, self.section)
        save_mark_entries(
            ut_item,
            self.teacher.user,
            [
                {"student": self.aisha, "status": "scored", "marks": Decimal("80")},
                {"student": self.vihaan, "status": "scored", "marks": Decimal("50")},
            ],
        )
        approve(submit(ut_item, self.teacher.user), self.coordinator)
        mid_item = ensure_marks_draft(self.teacher.user, mid, self.math, self.section)
        save_mark_entries(
            mid_item,
            self.teacher.user,
            [
                {"student": self.aisha, "status": "scored", "marks": Decimal("90")},
                {"student": self.vihaan, "status": "scored", "marks": Decimal("40")},
            ],
        )
        approve(submit(mid_item, self.teacher.user), self.coordinator)
        result = weighted_total_for_student(self.aisha, "2025-26", term="1")
        # (80*10 + 90*20) / 30 = 86.67
        self.assertEqual(result["total"], "86.67")
        self.assertEqual(result["grade"], "A2")
        self.assertTrue(result["passed"])

    def test_exempt_excluded_from_average(self):
        item = ensure_marks_draft(self.admin, self.exam, self.eng, self.section)
        save_mark_entries(
            item,
            self.admin,
            [
                {"student": self.aisha, "status": "exempt", "marks": None},
                {"student": self.vihaan, "status": "scored", "marks": Decimal("40")},
            ],
        )
        item = submit(item, self.admin)
        approve(item, self.coordinator)
        # Only math missing → treated as 0 in exam average when computing with math sheet too
        math_item = self._fill_and_submit(scores={self.aisha.pk: "100", self.vihaan.pk: "100"})
        approve(math_item, self.coordinator)
        result = weighted_total_for_student(self.aisha, "2025-26", term="1")
        # Exam has math 100% and eng exempt → exam pct 100
        self.assertEqual(result["total"], "100.00")


class ReportCardReleaseTests(MarksFixtures):
    def test_parent_sees_nothing_before_release(self):
        item = self._fill_and_submit()
        approve(item, self.coordinator)
        card = ensure_report_card_draft(self.admin, self.aisha, "2025-26", "1")
        submit(card, self.admin)
        approve(card, self.coordinator)
        self.assertFalse(parents_may_see_report_cards(self.school, "2025-26", "1"))
        self.assertEqual(visible_report_cards_for_parent(self.parent), [])
        self.client.force_login(self.parent)
        response = self.client.get(reverse("marks_parent"))
        self.assertContains(response, "Nothing released yet")
        publish(card, self.admin)
        set_release_schedule(self.admin, "2025-26", "1", release_now=True)
        self.assertTrue(parents_may_see_report_cards(self.school, "2025-26", "1"))
        cards = visible_report_cards_for_parent(self.parent)
        self.assertEqual(len(cards), 1)
        response = self.client.get(reverse("marks_report_card", args=[cards[0].pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Aisha Rahman")

    def test_parent_sees_only_own_child(self):
        item = self._fill_and_submit()
        approve(item, self.coordinator)
        other = make_student(self.school, self.section, "Other Child", "2499", "9")
        for student in (self.aisha, other):
            card = ensure_report_card_draft(self.admin, student, "2025-26", "1")
            submit(card, self.admin)
            approve(card, self.coordinator)
            publish(card, self.admin)
        set_release_schedule(self.admin, "2025-26", "1", release_now=True)
        cards = visible_report_cards_for_parent(self.parent)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].report_card.student_id, self.aisha.pk)
        other_card = live_report_card(other, "2025-26", "1")
        self.client.force_login(self.parent)
        self.assertEqual(
            self.client.get(reverse("marks_report_card", args=[other_card.pk])).status_code,
            404,
        )


class TenantIsolationTests(MarksFixtures):
    def test_other_school_cannot_see_marks_sheet(self):
        item = self._fill_and_submit()
        other = open_school("Other School", "other")
        other_admin = make_user(other, "Other Admin", "oa@other.test", User.Role.ADMIN)
        with tenant_context(other):
            self.client.force_login(other_admin)
            self.client.defaults["HTTP_HOST"] = "other.localhost"
            response = self.client.get(reverse("marks_sheet", args=[item.pk]))
            self.assertEqual(response.status_code, 404)


class SupportApiUnaffectedTests(MarksFixtures):
    def test_results_hub_and_support_urls_still_resolve(self):
        response = self.client.get(reverse("results"), follow=True)
        self.assertEqual(response.status_code, 200)
        from karobapaar.platform import support_api

        self.assertTrue(hasattr(support_api, "TimetableLookup"))


class ConcurrentMarksApproveTests(TransactionTestCase):
    def setUp(self):
        self.school = open_school("Conc School", "conc")
        self._tenant = tenant_context(self.school)
        self._tenant.__enter__()
        self.addCleanup(self._tenant.__exit__, None, None, None)
        SchoolSettings.objects.get_or_create(school=self.school)
        self.admin = make_user(self.school, "Admin", "admin@c.test", User.Role.ADMIN)
        self.coordinator = make_user(self.school, "Coord", "coord@c.test", User.Role.COORDINATOR)
        self.teacher = make_teacher(self.school, "Teach", "t@c.test", "T1")
        self.section = make_section(self.school, "6", "A", self.teacher)
        self.math = _subject(self.school)
        TeacherSubject.objects.create(school=self.school, teacher=self.teacher, subject=self.math)
        self.exam = _exam(self.school)
        ExamSubject.objects.create(
            school=self.school, exam=self.exam, subject=self.math, max_marks=Decimal("100")
        )
        self.s1 = make_student(self.school, self.section, "S1", "1", "1")
        period = Period.objects.create(
            school=self.school,
            number=1,
            name="P1",
            start_time="09:00",
            end_time="09:45",
        )
        draft = ensure_timetable_draft(self.admin, self.section)
        save_timetable_slots(
            draft,
            self.admin,
            [{"weekday": 0, "period": period, "subject": self.math, "teacher": self.teacher}],
        )
        submit(draft, self.admin)
        approve(draft, self.coordinator)
        item = ensure_marks_draft(self.teacher.user, self.exam, self.math, self.section)
        save_mark_entries(
            item,
            self.teacher.user,
            [{"student": self.s1, "status": "scored", "marks": Decimal("55")}],
        )
        self.item = submit(item, self.teacher.user)

    def test_two_concurrent_approves_one_winner(self):
        results = []
        results_lock = threading.Lock()
        barrier = threading.Barrier(2)
        item_id = self.item.pk

        @closes_connection
        def attempt(actor):
            close_old_connections()
            try:
                with tenant_context(self.school):
                    barrier.wait(timeout=5)
                    approve(WorkItem(pk=item_id), actor)
                    with results_lock:
                        results.append("ok")
            except (WorkflowError, PermissionDenied):
                with results_lock:
                    results.append("blocked")
            except Exception:
                with results_lock:
                    results.append("error:" + traceback.format_exc())
            finally:
                close_old_connections()

        threads = [
            threading.Thread(target=attempt, args=(self.coordinator,)),
            threading.Thread(target=attempt, args=(self.admin,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertFalse(any(r.startswith("error:") for r in results), results)
        self.assertEqual(sorted(results), ["blocked", "ok"])
        self.item.refresh_from_db()
        self.assertEqual(self.item.state, WorkItem.State.APPROVED)


class HalfFinishedMarksTests(MarksFixtures):
    def _post(self, action, aisha, vihaan, status="scored"):
        self.client.force_login(self.teacher.user)
        return self.client.post(
            reverse("marks_grid", args=[self.exam.pk, self.section.pk, self.math.pk]),
            {
                "action": action,
                f"status_{self.aisha.pk}": status,
                f"marks_{self.aisha.pk}": aisha,
                f"status_{self.vihaan.pk}": "scored",
                f"marks_{self.vihaan.pk}": vihaan,
            },
            follow=True,
        )

    def _item(self):
        return WorkItem.objects.get(kind=WorkItem.Kind.MARKS, marks_sheet__exam=self.exam)

    def test_draft_can_be_saved_with_gaps(self):
        page = self._post("save", "61", "")
        self.assertContains(page, "Draft saved. 1 student still to fill in.")
        self.assertContains(page, 'value="61.00"')
        item = self._item()
        self.assertEqual(
            list(item.mark_entries.values_list("student_id", "marks")),
            [(self.aisha.pk, Decimal("61.00"))],
        )
        page = self._post("save", "61", "0")
        self.assertContains(page, "Draft saved.")
        self.assertNotContains(page, "still to fill in")
        self.assertEqual(self._item().mark_entries.count(), 2)

    def test_clearing_a_mark_removes_it(self):
        self._post("save", "61", "50")
        self._post("save", "", "50")
        self.assertEqual(
            list(self._item().mark_entries.values_list("student_id", flat=True)), [self.vihaan.pk]
        )

    def test_submit_with_gaps_is_refused_but_kept_as_draft(self):
        page = self._post("submit", "61", "")
        self.assertContains(page, "Still missing: Vihaan")
        self.assertContains(page, "Your marks are saved as a draft.")
        self.assertContains(page, 'value="61.00"')
        self.assertEqual(self._item().state, WorkItem.State.DRAFT)
        self._post("submit", "61", "50")
        self.assertEqual(self._item().state, WorkItem.State.SUBMITTED)

    def test_wrong_number_keeps_what_was_typed(self):
        for wrong in ("999", "-1", "abc", "NaN"):
            page = self._post("save", "61", wrong)
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, 'value="61"')
            self.assertContains(page, f'value="{wrong}"')
            self.assertNotContains(page, "Draft saved.")
            self.assertEqual(self._item().mark_entries.count(), 0)

    def test_wrong_number_keeps_an_absent_choice(self):
        page = self._post("save", "", "999", status="absent")
        self.assertContains(page, '<option value="absent" selected>')


class ScreenSmokeTests(MarksFixtures):
    def test_teacher_and_admin_screens(self):
        self.client.force_login(self.teacher.user)
        self.assertEqual(self.client.get(reverse("marks_teacher")).status_code, 200)
        self.assertEqual(
            self.client.get(
                reverse("marks_grid", args=[self.exam.pk, self.section.pk, self.math.pk])
            ).status_code,
            200,
        )
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("marks_admin")).status_code, 200)
        self.assertEqual(self.client.get(reverse("marks_review")).status_code, 200)
        self.assertEqual(self.client.get(reverse("marks_office")).status_code, 200)

    def test_office_csv(self):
        item = self._fill_and_submit()
        approve(item, self.coordinator)
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("marks_office_csv", args=[self.exam.pk, self.section.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response["Content-Type"])
        body = response.content.decode()
        self.assertIn("Aisha Rahman", body)
        self.assertIn("80", body)


class Phase6VerificationTests(MarksFixtures):
    """Proof cases for Phase 6 verification checklist (a–j)."""

    def test_a_submitter_cannot_approve_including_admin_and_coordinator_owners(self):
        # Teacher submit → teacher cannot approve (no review role).
        teacher_item = self._fill_and_submit(actor=self.teacher.user)
        with self.assertRaises(PermissionDenied):
            approve(teacher_item, self.teacher.user)
        # Admin owns/submits → admin cannot approve (maker-checker).
        admin_item = ensure_marks_draft(self.admin, self.exam, self.eng, self.section)
        save_mark_entries(
            admin_item,
            self.admin,
            [
                {"student": self.aisha, "status": "scored", "marks": Decimal("40")},
                {"student": self.vihaan, "status": "scored", "marks": Decimal("30")},
            ],
        )
        admin_item = submit(admin_item, self.admin)
        with self.assertRaises(WorkflowError) as ctx:
            approve(admin_item, self.admin)
        self.assertIn("cannot approve", str(ctx.exception).lower())
        approve(admin_item, self.coordinator)
        # Coordinator owns/submits → coordinator cannot approve; admin can.
        sci = _subject(self.school, "Science", "SCI")
        ExamSubject.objects.create(
            school=self.school, exam=self.exam, subject=sci, max_marks=Decimal("100")
        )
        coord_item = ensure_marks_draft(self.coordinator, self.exam, sci, self.section)
        save_mark_entries(
            coord_item,
            self.coordinator,
            [
                {"student": self.aisha, "status": "scored", "marks": Decimal("55")},
                {"student": self.vihaan, "status": "scored", "marks": Decimal("45")},
            ],
        )
        coord_item = submit(coord_item, self.coordinator)
        with self.assertRaises(WorkflowError):
            approve(coord_item, self.coordinator)
        approve(coord_item, self.admin)

    def test_b_teacher_assignment_without_published_timetable(self):
        """Rule: TeacherSubject AND (live TT slot OR class teacher of section)."""
        science = _subject(self.school, "Science", "SCI2")
        ExamSubject.objects.create(
            school=self.school, exam=self.exam, subject=science, max_marks=Decimal("100")
        )
        # Assigned subject teacher who is NOT class teacher, no live slot → denied.
        subject_only = make_teacher(self.school, "Slotless", "slotless@x.test", "T-SL")
        TeacherSubject.objects.create(school=self.school, teacher=subject_only, subject=science)
        self.assertFalse(can_enter_marks(subject_only.user, self.section, science))
        with self.assertRaises(PermissionDenied):
            ensure_marks_draft(subject_only.user, self.exam, science, self.section)
        # Class teacher with TeacherSubject, still no live TT for science → allowed via class-teacher path.
        TeacherSubject.objects.create(school=self.school, teacher=self.teacher, subject=science)
        self.assertEqual(self.section.class_teacher_id, self.teacher.pk)
        self.assertFalse(
            TimetableSlot.objects.filter(
                teacher=self.teacher,
                subject=science,
                section=self.section,
                work_item__state=WorkItem.State.PUBLISHED,
                work_item__superseded_at__isnull=True,
            ).exists()
        )
        self.assertTrue(can_enter_marks(self.teacher.user, self.section, science))
        # Wrong section even with TeacherSubject → denied.
        self.assertFalse(can_enter_marks(self.teacher.user, self.other_section, science))

    def test_c_absent_exempt_zero_distinct_in_three_exam_weighted_total(self):
        self.exam.archived_at = timezone.now()
        self.exam.save(update_fields=["archived_at"])
        # Three exams, single subject, weights 10 / 20 / 30.
        e1 = _exam(self.school, "V-UT1", term="1", weight="10")
        e2 = _exam(self.school, "V-Mid", term="1", weight="20")
        e3 = _exam(self.school, "V-Final", term="1", weight="30")
        for exam in (e1, e2, e3):
            ExamSubject.objects.create(
                school=self.school, exam=exam, subject=self.math, max_marks=Decimal("100")
            )

        def sheet(exam, aisha_score):
            item = ensure_marks_draft(self.teacher.user, exam, self.math, self.section)
            if aisha_score == "absent":
                aisha_row = {"student": self.aisha, "status": "absent", "marks": None}
            elif aisha_score == "exempt":
                aisha_row = {"student": self.aisha, "status": "exempt", "marks": None}
            else:
                aisha_row = {
                    "student": self.aisha,
                    "status": "scored",
                    "marks": Decimal(aisha_score),
                }
            save_mark_entries(
                item,
                self.teacher.user,
                [
                    aisha_row,
                    {"student": self.vihaan, "status": "scored", "marks": Decimal("50")},
                ],
            )
            return approve(submit(item, self.teacher.user), self.coordinator)

        sheet(e1, "80")  # 80%
        sheet(e2, "absent")  # 0% contribution, status absent
        sheet(e3, "0")  # scored zero → 0%
        result = weighted_total_for_student(self.aisha, "2025-26", term="1")
        lines = {line["exam"]: line for line in result["lines"]}
        self.assertEqual(lines["V-UT1"]["percent"], "80.00")
        self.assertEqual(lines["V-Mid"]["percent"], "0.00")
        self.assertEqual(lines["V-Mid"]["subjects"][0]["status"], "absent")
        self.assertIsNone(lines["V-Mid"]["subjects"][0]["marks"])
        self.assertEqual(lines["V-Final"]["percent"], "0.00")
        self.assertEqual(lines["V-Final"]["subjects"][0]["status"], "scored")
        self.assertEqual(lines["V-Final"]["subjects"][0]["marks"], "0.00")
        # (80*10 + 0*20 + 0*30) / 60 = 13.33
        self.assertEqual(result["total"], "13.33")
        self.assertEqual(result["grade"], "E")
        self.assertFalse(result["passed"])

        # Exempt drops that exam from the denominator entirely when all subjects exempt.
        e4 = _exam(self.school, "V-Exempt", term="1", weight="40")
        ExamSubject.objects.create(
            school=self.school, exam=e4, subject=self.math, max_marks=Decimal("100")
        )
        sheet(e4, "exempt")
        result2 = weighted_total_for_student(self.aisha, "2025-26", term="1")
        exempt_line = next(line for line in result2["lines"] if line["exam"] == "V-Exempt")
        self.assertTrue(exempt_line["excluded"])
        # Same weighted total as before — exempt exam weight not used.
        self.assertEqual(result2["total"], "13.33")

    def test_d_lock_correction_second_approver_history_and_report_recompute(self):
        item = self._fill_and_submit(scores={self.aisha.pk: "80", self.vihaan.pk: "70"})
        with self.assertRaises(WorkflowError):
            save_mark_entries(
                item,
                self.teacher.user,
                [
                    {"student": self.aisha, "status": "scored", "marks": Decimal("99")},
                    {"student": self.vihaan, "status": "scored", "marks": Decimal("70")},
                ],
            )
        item = approve(item, self.coordinator)
        item = publish(item, self.admin)
        card = ensure_report_card_draft(self.admin, self.aisha, "2025-26", "1")
        before_total = (card.report_card.snapshot or {}).get("total")
        self.assertIsNotNone(before_total)

        correction = request_correction(item, self.teacher.user, "Aisha was 85 not 80")
        self.assertEqual(correction.reason, "Aisha was 85 not 80")
        self.assertEqual(correction.revision, item.revision + 1)
        self.assertEqual(correction.supersedes_id, item.pk)
        correction = save_mark_entries(
            correction,
            self.teacher.user,
            [
                {"student": self.aisha, "status": "scored", "marks": Decimal("85")},
                {"student": self.vihaan, "status": "scored", "marks": Decimal("70")},
            ],
        )
        correction = submit(correction, self.teacher.user)
        # Submitter cannot approve the correction either.
        with self.assertRaises(PermissionDenied):
            approve(correction, self.teacher.user)
        correction = approve(correction, self.coordinator)
        correction = publish(correction, self.admin)
        item.refresh_from_db()
        self.assertIsNotNone(item.superseded_at)
        self.assertEqual(item.state, WorkItem.State.PUBLISHED)
        self.assertTrue(correction.is_live)
        # Old revision retained with its original entries.
        self.assertEqual(
            item.mark_entries.get(student=self.aisha).marks, Decimal("80.00")
        )
        card.refresh_from_db()
        card.report_card.refresh_from_db()
        after_total = (card.report_card.snapshot or {}).get("total")
        self.assertNotEqual(before_total, after_total)

    def test_e_parent_child_query_and_foreign_card_ids(self):
        item = self._fill_and_submit()
        approve(item, self.coordinator)
        other = make_student(self.school, self.section, "Other Child", "2500", "8")
        other_parent = make_user(
            self.school, "Other Parent", "oparent@sampleschool.edu.in", User.Role.PARENT
        )
        ParentLink.objects.create(school=self.school, parent=other_parent, student=other)
        for student in (self.aisha, other):
            card = ensure_report_card_draft(self.admin, student, "2025-26", "1")
            submit(card, self.admin)
            approve(card, self.coordinator)
            publish(card, self.admin)
        # Before release: nothing.
        self.client.force_login(self.parent)
        self.assertContains(self.client.get(reverse("marks_parent")), "Nothing released yet")
        self.assertEqual(
            self.client.get(
                reverse("marks_report_card", args=[live_report_card(self.aisha, "2025-26", "1").pk])
            ).status_code,
            404,
        )
        set_release_schedule(self.admin, "2025-26", "1", release_now=True)
        own = live_report_card(self.aisha, "2025-26", "1")
        foreign = live_report_card(other, "2025-26", "1")
        self.assertEqual(self.client.get(reverse("marks_report_card", args=[own.pk])).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("marks_report_card", args=[foreign.pk])).status_code, 404
        )
        # ?child= is ignored on marks screens and must not expose another child.
        leaked = self.client.get(reverse("marks_parent") + f"?child={other.pk}")
        self.assertEqual(leaked.status_code, 200)
        self.assertContains(leaked, "Aisha Rahman")
        self.assertNotContains(leaked, "Other Child")
        self.assertEqual(
            self.client.get(
                reverse("marks_report_card", args=[foreign.pk]) + f"?child={other.pk}"
            ).status_code,
            404,
        )

    def test_f_parent_sees_only_live_published_not_draft_or_correction(self):
        item = self._fill_and_submit(scores={self.aisha.pk: "80", self.vihaan.pk: "70"})
        approve(item, self.coordinator)
        draft_card = ensure_report_card_draft(self.admin, self.aisha, "2025-26", "1")
        self.assertEqual(draft_card.state, WorkItem.State.DRAFT)
        set_release_schedule(self.admin, "2025-26", "1", release_now=True)
        self.client.force_login(self.parent)
        self.assertEqual(
            self.client.get(reverse("marks_report_card", args=[draft_card.pk])).status_code, 404
        )
        submit(draft_card, self.admin)
        draft_card.refresh_from_db()
        self.assertEqual(draft_card.state, WorkItem.State.SUBMITTED)
        self.assertEqual(
            self.client.get(reverse("marks_report_card", args=[draft_card.pk])).status_code, 404
        )
        approve(draft_card, self.coordinator)
        publish(draft_card, self.admin)
        live = live_report_card(self.aisha, "2025-26", "1")
        self.assertEqual(self.client.get(reverse("marks_report_card", args=[live.pk])).status_code, 200)
        # Open a correction of the report card — parent must not see the pending revision.
        pending = request_correction(live, self.admin, "Fix snapshot")
        self.assertEqual(
            self.client.get(reverse("marks_report_card", args=[pending.pk])).status_code, 404
        )
        # Still sees the live published card, not the pending one.
        response = self.client.get(reverse("marks_report_card", args=[live.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(visible_report_cards_for_parent(self.parent)), [live])

    def test_g_school_b_cannot_touch_school_a_via_url_ids(self):
        item = self._fill_and_submit()
        approve(item, self.coordinator)
        card = ensure_report_card_draft(self.admin, self.aisha, "2025-26", "1")
        scale = ensure_default_grade_scale(self.school)
        other = open_school("Lakeview", "lakeview")
        other_admin = make_user(other, "Lake Admin", "la@lake.test", User.Role.ADMIN)
        with tenant_context(other):
            SchoolSettings.objects.get_or_create(school=other)
            self.client.force_login(other_admin)
            self.client.defaults["HTTP_HOST"] = "lakeview.localhost"
            targets = [
                reverse("marks_sheet", args=[item.pk]),
                reverse("marks_grid", args=[self.exam.pk, self.section.pk, self.math.pk]),
                reverse("marks_report_card", args=[card.pk]),
                reverse("report_card_review", args=[card.pk]),
                reverse("marks_office_csv", args=[self.exam.pk, self.section.pk]),
                reverse("marks_co_scholastic", args=[self.section.pk]),
            ]
            for url in targets:
                self.assertEqual(self.client.get(url).status_code, 404, url)
            # Grade scales stay tenant-scoped in the ORM.
            self.assertFalse(
                type(scale).objects.filter(pk=scale.pk).exists()
            )
            self.assertFalse(Exam.objects.filter(pk=self.exam.pk).exists())

    def test_i_actions_write_audit_events_with_old_and_new_values(self):
        item = ensure_marks_draft(self.teacher.user, self.exam, self.math, self.section)
        create_event = item.events.get(action=AuditEvent.Action.CREATE)
        self.assertIsNotNone(create_event.new_value)
        item = save_mark_entries(
            item,
            self.teacher.user,
            [
                {"student": self.aisha, "status": "scored", "marks": Decimal("80")},
                {"student": self.vihaan, "status": "scored", "marks": Decimal("70")},
            ],
        )
        edit_event = item.events.filter(action=AuditEvent.Action.EDIT).latest("pk")
        self.assertIn("marks", edit_event.old_value)
        self.assertIn("marks", edit_event.new_value)
        item = submit(item, self.teacher.user)
        submit_event = item.events.filter(action=AuditEvent.Action.SUBMIT).latest("pk")
        self.assertEqual(submit_event.old_value["state"], "draft")
        self.assertEqual(submit_event.new_value["state"], "submitted")
        self.assertIn("marks", submit_event.new_value)
        item = return_to_author(item, self.coordinator, "Fix totals")
        ret = item.events.filter(action=AuditEvent.Action.RETURN).latest("pk")
        self.assertEqual(ret.old_value["state"], "submitted")
        self.assertEqual(ret.new_value["state"], "returned")
        item = submit(item, self.teacher.user)
        item = approve(item, self.coordinator)
        appr = item.events.filter(action=AuditEvent.Action.APPROVE).latest("pk")
        self.assertEqual(appr.old_value["state"], "submitted")
        self.assertEqual(appr.new_value["state"], "approved")
        item = publish(item, self.admin)
        pub = item.events.filter(action=AuditEvent.Action.PUBLISH).latest("pk")
        self.assertEqual(pub.old_value["state"], "approved")
        self.assertEqual(pub.new_value["state"], "published")
        correction = request_correction(item, self.teacher.user, "Typo")
        corr = correction.events.filter(action=AuditEvent.Action.CORRECTION).latest("pk")
        self.assertIsNotNone(corr.new_value)
        self.assertIn("Typo", corr.note)

    def test_j_csv_school_scoped_and_blocked_for_teacher_and_parent(self):
        item = self._fill_and_submit()
        approve(item, self.coordinator)
        # Foreign school exam/section IDs → 404 for this school's admin.
        other = open_school("CSV Other", "csvother")
        with tenant_context(other):
            o_section = make_section(other, "1", "A")
            o_exam = _exam(other, "Other Exam")
            o_subj = _subject(other, "Other Math", "OM")
            ExamSubject.objects.create(
                school=other, exam=o_exam, subject=o_subj, max_marks=Decimal("100")
            )
            o_student = make_student(other, o_section, "Hidden", "H-1")
        self.client.force_login(self.admin)
        self.assertEqual(
            self.client.get(
                reverse("marks_office_csv", args=[o_exam.pk, o_section.pk])
            ).status_code,
            404,
        )
        ok = self.client.get(reverse("marks_office_csv", args=[self.exam.pk, self.section.pk]))
        self.assertEqual(ok.status_code, 200)
        self.assertIn("Aisha Rahman", ok.content.decode())
        self.assertNotIn("Hidden", ok.content.decode())
        self.client.force_login(self.teacher.user)
        self.assertEqual(
            self.client.get(
                reverse("marks_office_csv", args=[self.exam.pk, self.section.pk])
            ).status_code,
            403,
        )
        self.client.force_login(self.parent)
        self.assertEqual(
            self.client.get(
                reverse("marks_office_csv", args=[self.exam.pk, self.section.pk])
            ).status_code,
            403,
        )
