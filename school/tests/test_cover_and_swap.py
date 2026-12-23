"""Substitutes for teachers on leave, and swapping lessons between two classes."""

from datetime import date, timedelta
from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.urls import reverse

from school.cover import assign_substitute, lessons_needing_cover, remove_substitute, upcoming_cover
from school.leave import approve_leave, cancel_approved_leave
from school.models import (
    LeaveRequest,
    Notification,
    ParentLink,
    SchoolAuditEvent,
    Substitution,
    TimetableSlot,
    User,
)
from school.tenancy import tenant_context
from school.tests.test_phase1 import make_student, make_teacher, make_user, open_school
from school.tests.test_phase5_timetable import TimetableFixtures
from school.timetable import (
    live_timetable,
    open_timetable_for,
    set_lesson,
    swap_lessons,
    today_slots_for_section,
    today_slots_for_teacher,
)
from workflow.models import WorkItem
from workflow.services import WorkflowError, publish_timetable_directly

MONDAY = date(2026, 11, 16)


class Base(TimetableFixtures):
    def setUp(self):
        super().setUp()
        self.teacher_c = make_teacher(self.school, "Iyer Teacher", "iyer@x.test", "T-IYE")
        for target in ("attendance", "cover", "views.insight_views", "views.timetable_views", "views.dashboards"):
            patcher = patch(f"school.{target}.school_today", return_value=MONDAY)
            patcher.start()
            self.addCleanup(patcher.stop)

    def lesson(self, section, day, period, subject, teacher):
        set_lesson(section, self.admin, weekdays=[day], period=period, subject=subject, teacher=teacher)

    def publish(self, *sections):
        for section in sections:
            publish_timetable_directly(open_timetable_for(section), self.admin)

    def live(self, section, day, period):
        return live_timetable(section).timetable_slots.get(weekday=day, period=period)

    def assertNoTeacherTwice(self):
        booked = list(
            TimetableSlot.objects.filter(
                work_item__state=WorkItem.State.PUBLISHED, work_item__superseded_at__isnull=True
            ).values_list("teacher", "weekday", "period")
        )
        self.assertEqual(len(booked), len(set(booked)))


class CoverTests(Base):
    def setUp(self):
        super().setUp()
        self.lesson(self.section_a, 0, self.p1, self.math, self.teacher_a)
        self.lesson(self.section_b, 0, self.p1, self.eng, self.teacher_b)
        self.publish(self.section_a, self.section_b)
        self.leave = self.away(self.teacher_a)

    def away(self, teacher, day=MONDAY):
        leave = LeaveRequest.objects.create(
            school=self.school, kind=LeaveRequest.Kind.TEACHER, status=LeaveRequest.Status.SUBMITTED,
            teacher=teacher, from_date=day, to_date=day, reason="Private reason", submitted_by=teacher.user,
        )
        return approve_leave(self.coordinator, leave)

    def assign(self, teacher, day=MONDAY, actor=None):
        return assign_substitute(
            actor or self.admin, self.school, day=day,
            section_id=self.section_a.pk, period_id=self.p1.pk, teacher_id=teacher.pk,
        )

    def alerts(self, teacher):
        return list(
            Notification.objects.filter(recipient=teacher.user, event_type="cover_lesson").order_by("pk")
        )

    def test_office_books_a_free_teacher_who_is_told(self):
        self.client.force_login(self.coordinator)
        response = self.client.post(
            reverse("substitutions"),
            {"action": "assign", "day": MONDAY.isoformat(), "section": self.section_a.pk,
             "period": self.p1.pk, "teacher": self.teacher_c.pk},
            follow=True,
        )
        self.assertContains(response, "Iyer Teacher will take Class 7 A")
        self.assertEqual(lessons_needing_cover(self.school, MONDAY)["open"], 0)
        (alert,) = self.alerts(self.teacher_c)
        self.assertIn("Class 7 A", alert.title)
        self.assertNotIn("Private reason", alert.body)
        self.assertTrue(SchoolAuditEvent.objects.filter(action="cover_assign").exists())

    def test_busy_or_away_teachers_cannot_be_booked(self):
        for teacher in (self.teacher_b, self.teacher_a):
            with self.assertRaises(WorkflowError):
                self.assign(teacher)
        self.assertFalse(Substitution.objects.exists())

    def test_one_substitute_cannot_take_two_classes_at_once(self):
        self.away(self.teacher_b)
        self.assign(self.teacher_c)
        with self.assertRaises(WorkflowError):
            assign_substitute(
                self.admin, self.school, day=MONDAY,
                section_id=self.section_b.pk, period_id=self.p1.pk, teacher_id=self.teacher_c.pk,
            )
        with self.assertRaises(IntegrityError), transaction.atomic():
            Substitution.objects.create(
                school=self.school, day=MONDAY, section=self.section_b, period=self.p1, subject=self.eng,
                absent_teacher=self.teacher_b, substitute=self.teacher_c, assigned_by=self.admin,
            )

    def test_changing_and_removing_tells_the_first_teacher(self):
        other = make_teacher(self.school, "Das Teacher", "das@x.test", "T-DAS")
        self.assign(self.teacher_c)
        self.assign(other)
        self.assertIn("no longer needs you", self.alerts(self.teacher_c)[-1].title)
        remove_substitute(
            self.admin, self.school, day=MONDAY, section_id=self.section_a.pk, period_id=self.p1.pk
        )
        self.assertEqual(len(self.alerts(other)), 2)
        self.assertEqual(lessons_needing_cover(self.school, MONDAY)["open"], 1)

    def test_everyone_sees_the_substitute_that_day_only(self):
        self.assign(self.teacher_c)
        (lesson,) = today_slots_for_section(self.section_a, MONDAY)["slots"]
        self.assertEqual(lesson.substitute, self.teacher_c)
        (lesson,) = today_slots_for_section(self.section_a, MONDAY + timedelta(days=7))["slots"]
        self.assertIsNone(lesson.substitute)
        (cover,) = today_slots_for_teacher(self.teacher_c, MONDAY)["slots"]
        self.assertEqual(cover["covering"], self.teacher_a)
        self.client.force_login(self.teacher_c.user)
        self.assertContains(self.client.get(reverse("home")), "In place of Rao Teacher")
        parent = make_user(self.school, "Parent One", "p1@x.test", User.Role.PARENT)
        ParentLink.objects.create(
            school=self.school, parent=parent, student=make_student(self.school, self.section_a, "Asha", "C-1", "1")
        )
        self.client.force_login(parent)
        with patch("school.privacy.parent_needs_consent", return_value=False):
            page = self.client.get(reverse("timetable_child"))
        self.assertContains(page, "Iyer Teacher (substitute)")

    def test_cancelling_leave_releases_the_substitute(self):
        self.assign(self.teacher_c)
        cancel_approved_leave(self.coordinator, self.leave)
        self.assertIsNotNone(Substitution.objects.get().cancelled_at)
        self.assertIn("no longer needs you", self.alerts(self.teacher_c)[-1].title)
        self.assertEqual(today_slots_for_teacher(self.teacher_c, MONDAY)["slots"], [])

    def test_substitute_going_on_leave_reopens_the_lesson(self):
        self.assign(self.teacher_c)
        self.away(self.teacher_c)
        self.assertEqual(lessons_needing_cover(self.school, MONDAY)["open"], 1)
        self.assertIsNotNone(Substitution.objects.get().cancelled_at)

    def test_publishing_a_changed_timetable_releases_the_substitute(self):
        self.assign(self.teacher_c)
        set_lesson(self.section_a, self.admin, weekdays=[0], period=self.p1)
        self.lesson(self.section_a, 1, self.p1, self.math, self.teacher_a)
        self.publish(self.section_a)
        self.assertIsNotNone(Substitution.objects.get().cancelled_at)

    def test_office_is_told_when_a_swap_releases_a_substitute(self):
        self.assign(self.teacher_c)
        self.client.force_login(self.admin)
        page = self.client.post(
            reverse("timetable_lesson", args=[self.section_a.pk, 0, self.p1.pk]),
            {"action": "swap", "slot": self.live(self.section_a, 0, self.p1).pk,
             "swap_with": self.live(self.section_b, 0, self.p1).pk},
            headers={"HX-Request": "true"},
        )
        self.assertContains(page, "1 substitute booking no longer matched")

    def test_who_and_when(self):
        with self.assertRaises(PermissionDenied):
            self.assign(self.teacher_c, actor=self.teacher_b.user)
        self.client.force_login(self.teacher_b.user)
        self.assertEqual(self.client.post(reverse("substitutions"), {"day": MONDAY.isoformat()}).status_code, 403)
        self.assertNotContains(self.client.get(reverse("substitutions")), "Choose a teacher")
        with self.assertRaises(WorkflowError):
            self.assign(self.teacher_c, day=MONDAY - timedelta(days=7))
        other = open_school("Lakeview", "lakeview-x")
        with tenant_context(other):
            outsider = make_teacher(other, "Outside", "o@x.test", "T-OUT")
        with self.assertRaises(WorkflowError):
            self.assign(outsider)

    def test_future_cover_is_listed_for_the_teacher(self):
        later = MONDAY + timedelta(days=7)
        self.away(self.teacher_a, later)
        self.assign(self.teacher_c, day=later)
        self.assertEqual([b.day for b in upcoming_cover(self.teacher_c)], [later])
        self.client.force_login(self.teacher_c.user)
        self.assertContains(self.client.get(reverse("timetable_mine")), "Lessons to cover soon")


class SwapTests(Base):
    def setUp(self):
        super().setUp()
        for day in (0, 2):
            self.lesson(self.section_a, day, self.p1, self.math, self.teacher_a)
            self.lesson(self.section_b, day, self.p1, self.eng, self.teacher_b)

    def slots(self, day=0):
        def find(section):
            item = open_timetable_for(section) or live_timetable(section)
            return item.timetable_slots.get(weekday=day, period=self.p1)

        return {"slot_id": find(self.section_a).pk, "other_slot_id": find(self.section_b).pk}

    def test_published_classes_swap_and_go_live_together(self):
        self.publish(self.section_a, self.section_b)
        swap_lessons(self.section_a, self.admin, **self.slots())
        self.assertEqual(self.live(self.section_a, 0, self.p1).teacher, self.teacher_b)
        self.assertEqual(self.live(self.section_a, 0, self.p1).subject, self.eng)
        self.assertEqual(self.live(self.section_b, 0, self.p1).teacher, self.teacher_a)
        self.assertEqual(self.live(self.section_a, 2, self.p1).teacher, self.teacher_a)
        self.assertIsNone(open_timetable_for(self.section_a))
        self.assertNoTeacherTwice()

    def test_every_day_and_back_again(self):
        self.publish(self.section_a, self.section_b)
        done = swap_lessons(self.section_a, self.admin, every_day=True, **self.slots())
        self.assertEqual(done["days"], [0, 2])
        self.assertNoTeacherTwice()
        swap_lessons(self.section_a, self.admin, every_day=True, **self.slots())
        self.assertEqual(self.live(self.section_a, 2, self.p1).teacher, self.teacher_a)
        self.assertNoTeacherTwice()

    def test_unpublished_classes_swap_without_publishing(self):
        swap_lessons(self.section_a, self.coordinator, **self.slots())
        self.assertIsNone(live_timetable(self.section_a))
        self.publish(self.section_a, self.section_b)
        self.assertEqual(self.live(self.section_b, 0, self.p1).teacher, self.teacher_a)
        self.assertNoTeacherTwice()

    def test_one_published_and_one_not(self):
        self.publish(self.section_a)
        swap_lessons(self.section_a, self.admin, **self.slots())
        self.assertEqual(self.live(self.section_a, 0, self.p1).teacher, self.teacher_b)
        self.assertIsNone(live_timetable(self.section_b))
        self.publish(self.section_b)
        self.assertNoTeacherTwice()

    def test_other_unpublished_changes_are_never_published_by_a_swap(self):
        self.publish(self.section_a, self.section_b)
        self.lesson(self.section_b, 4, self.p2, self.math, self.teacher_c)
        with self.assertRaisesMessage(WorkflowError, "Class 7 B has changes that are not published yet"):
            swap_lessons(self.section_a, self.admin, **self.slots())
        self.assertEqual(self.live(self.section_a, 0, self.p1).teacher, self.teacher_a)

    def test_coordinator_cannot_swap_published_lessons(self):
        self.publish(self.section_a, self.section_b)
        with self.assertRaisesMessage(WorkflowError, "Only the school admin"):
            swap_lessons(self.section_a, self.coordinator, **self.slots())

    def test_stale_or_mismatched_lessons_are_refused(self):
        ids = self.slots()
        wrong = {**ids, "other_slot_id": self.slots(2)["other_slot_id"]}
        for bad in (wrong, {**ids, "other_slot_id": 0}, {**ids, "other_slot_id": ids["slot_id"]}):
            with self.assertRaisesMessage(WorkflowError, "just changed"):
                swap_lessons(self.section_a, self.admin, **bad)

    def test_swap_from_the_lesson_panel(self):
        self.publish(self.section_a, self.section_b)
        self.client.force_login(self.admin)
        url = reverse("timetable_lesson", args=[self.section_a.pk, 0, self.p1.pk])
        self.assertContains(self.client.get(url, headers={"HX-Request": "true"}), "Swap with another class")
        ids = self.slots()
        page = self.client.post(
            url, {"action": "swap", "slot": ids["slot_id"], "swap_with": ids["other_slot_id"]},
            headers={"HX-Request": "true"},
        )
        self.assertContains(page, "Swapped with Class 7 B")
        self.client.force_login(self.coordinator)
        self.assertNotContains(self.client.get(url, headers={"HX-Request": "true"}), "Swap with another class")
