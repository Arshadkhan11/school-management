"""School day, any number of subjects, one-lesson editing, admin publishing, and insights."""

from datetime import date, time, timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.test import SimpleTestCase
from django.urls import reverse

from school.attendance_report import build_monthly_report
from school.calendar import day_status, working_days_in_range
from school.cover import lessons_needing_cover
from school.insights import often_absent, student_month
from school.models import (
    LEAVE_ONLY_REASON,
    AttendanceMark,
    CalendarEntry,
    LeaveRequest,
    Period,
    SchoolAuditEvent,
    Subject,
    TeacherSubject,
    TimetableSlot,
    User,
)
from school.tenancy import tenant_context
from school.tests.test_phase1 import make_section, make_student, make_teacher, make_user, open_school
from school.tests.test_phase5_timetable import TimetableFixtures
from school.timetable import (
    copy_day,
    live_timetable,
    open_timetable_for,
    set_lesson,
    undo_unpublished_changes,
    working_weekdays,
)
from school.timetable_setup import add_subjects, plan_school_day, remove_subject, save_school_day
from workflow.models import AuditEvent, WorkItem
from workflow.services import WorkflowError, publish_timetable_directly, submit

MONDAY = date(2026, 11, 16)


class SchoolDayTests(TimetableFixtures):
    def _post(self, **changes):
        data = {"action": "save"}
        for period, kind in ((self.p1, "class"), (self.p2, "class"), (self.lunch, "lunch")):
            data[f"name_{period.pk}"] = period.name
            data[f"kind_{period.pk}"] = kind
            data[f"start_{period.pk}"] = f"{period.start_time:%H:%M}"
            data[f"end_{period.pk}"] = f"{period.end_time:%H:%M}"
        data.update(changes)
        return self.client.post(reverse("timetable_periods"), data)

    def test_admin_changes_timings_and_adds_a_tea_break(self):
        response = self._post(
            **{
                f"start_{self.p2.pk}": "10:00",
                f"end_{self.p2.pk}": "10:30",
                "name_new": "Tea break",
                "kind_new": "tea",
                "start_new": "09:45",
                "end_new": "10:00",
            }
        )
        self.assertEqual(response.status_code, 302)
        day = list(Period.objects.order_by("number").values_list("number", "name", "break_type"))
        self.assertEqual(
            day,
            [(1, "Period 1", ""), (2, "Tea break", "tea"), (3, "Period 2", ""), (4, "Lunch", "lunch")],
        )
        self.assertTrue(
            SchoolAuditEvent.objects.filter(note="School day timings changed.", actor=self.admin).exists()
        )

    def test_overlap_is_refused_and_typed_values_stay(self):
        response = self._post(**{f"start_{self.p2.pk}": "09:30", f"name_{self.p2.pk}": "Second class"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "before Period 1 ends at 09:45")
        self.assertContains(response, "Second class")
        self.p2.refresh_from_db()
        self.assertEqual(self.p2.start_time, time(9, 45))

    def test_period_with_lessons_cannot_be_removed_or_turned_into_a_break(self):
        set_lesson(self.section_a, self.admin, weekdays=[0], period=self.p1, subject=self.math, teacher=self.teacher_a)
        self.assertContains(self._post(remove=str(self.p1.pk)), "it has lessons in Class 7 A")
        self.assertContains(self._post(**{f"kind_{self.p1.pk}": "tea"}), "cannot become a break")

    def test_period_only_in_old_timetables_can_be_removed_and_history_is_kept(self):
        set_lesson(self.section_a, self.admin, weekdays=[0], period=self.p1, subject=self.math, teacher=self.teacher_a)
        old = publish_timetable_directly(open_timetable_for(self.section_a), self.admin)
        set_lesson(self.section_a, self.admin, weekdays=[0], period=self.p1)
        set_lesson(self.section_a, self.admin, weekdays=[0], period=self.p2, subject=self.math, teacher=self.teacher_a)
        publish_timetable_directly(open_timetable_for(self.section_a), self.admin)
        self.assertEqual(self._post(remove=str(self.p1.pk)).status_code, 302)
        self.p1.refresh_from_db()
        self.assertIsNotNone(self.p1.archived_at)
        self.assertEqual(old.timetable_slots.count(), 1)
        self.assertNotContains(self.client.get(reverse("timetable_periods")), "Period 1")
        # The freed number can be used again.
        self.assertEqual(
            self._post(name_new="Early", kind_new="class", start_new="08:00", end_new="08:30").status_code, 302
        )

    def test_plan_builds_the_whole_day(self):
        rows = plan_school_day(
            first_start=time(8, 0), classes=8, minutes=40,
            tea_after=2, tea_minutes=15, lunch_after=5, lunch_minutes=30,
        )
        self.assertEqual(len(rows), 10)
        self.assertEqual([r["name"] for r in rows if r["kind"] != "class"], ["Tea break", "Lunch break"])
        self.assertEqual((rows[0]["start"], rows[-1]["end"]), (time(8, 0), time(14, 5)))
        with self.assertRaises(WorkflowError):
            plan_school_day(
                first_start=time(20, 0), classes=8, minutes=60,
                tea_after=0, tea_minutes=0, lunch_after=0, lunch_minutes=0,
            )

    def test_plan_form_creates_the_day_for_a_new_school(self):
        Period.objects.all().delete()
        response = self.client.post(
            reverse("timetable_periods"),
            {
                "action": "plan", "first_start": "07:30", "classes": "7", "minutes": "45",
                "tea_after": "3", "tea_minutes": "10", "lunch_after": "0", "lunch_minutes": "0",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Period.objects.filter(is_break=False).count(), 7)
        self.assertEqual(Period.objects.filter(is_break=True).count(), 1)

    def test_teacher_cannot_change_the_day(self):
        self.client.force_login(self.teacher_a.user)
        self.assertEqual(self._post().status_code, 403)


class SubjectTests(TimetableFixtures):
    def test_any_number_of_subjects(self):
        names = [f"Subject {n}" for n in range(1, 26)]
        response = self.client.post(reverse("timetable_subjects"), {"names": "\n".join(names)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Subject.objects.count(), 27)
        self.assertEqual(Subject.objects.values("code").distinct().count(), 27)
        page = self.client.get(reverse("timetable_lesson", args=[self.section_a.pk, 0, self.p1.pk]))
        self.assertContains(page, "Subject 25")

    def test_rename_and_choose_teachers(self):
        response = self.client.post(
            reverse("timetable_subject_edit", args=[self.math.pk]),
            {"name": "Maths", "code": "MAT", "teachers": [self.teacher_b.pk]},
        )
        self.assertEqual(response.status_code, 302)
        self.math.refresh_from_db()
        self.assertEqual((self.math.name, self.math.code), ("Maths", "MAT"))
        self.assertEqual(
            list(TeacherSubject.objects.filter(subject=self.math).values_list("teacher_id", flat=True)),
            [self.teacher_b.pk],
        )

    def test_duplicate_is_refused_and_typing_kept(self):
        response = self.client.post(reverse("timetable_subjects"), {"names": "Hindi\nmathematics"})
        self.assertContains(response, "already on the list")
        self.assertContains(response, "Hindi\nmathematics")
        self.assertEqual(Subject.objects.count(), 2)

    def test_removed_subject_comes_back_with_its_history(self):
        remove_subject(self.eng)
        self.assertNotIn(self.eng, self.client.get(reverse("timetable_subjects")).context["subjects"])
        (back,) = add_subjects(self.school, ["english"])
        self.assertEqual(back.pk, self.eng.pk)

    def test_subject_in_use_is_kept(self):
        set_lesson(self.section_a, self.admin, weekdays=[0], period=self.p1, subject=self.math, teacher=self.teacher_a)
        with self.assertRaises(WorkflowError):
            remove_subject(self.math)


class LessonEditingTests(TimetableFixtures):
    def _url(self, section=None, day=0, period=None):
        return reverse("timetable_lesson", args=[(section or self.section_a).pk, day, (period or self.p1).pk])

    def _save(self, section=None, day=0, period=None, hx=True, **data):
        headers = {"HTTP_HX_REQUEST": "true"} if hx else {}
        return self.client.post(self._url(section, day, period), {"action": "save", **data}, **headers)

    def test_opening_a_lesson_does_not_create_a_draft(self):
        self.client.get(self._url())
        self.assertIsNone(open_timetable_for(self.section_a))

    def test_same_lesson_on_several_days(self):
        self._save(subject=self.math.pk, teacher=self.teacher_a.pk, also=["2", "4"])
        slots = open_timetable_for(self.section_a).timetable_slots
        self.assertEqual(sorted(slots.values_list("weekday", flat=True)), [0, 2, 4])

    def test_busy_teacher_is_refused_everywhere_and_nothing_is_lost(self):
        self._save(subject=self.math.pk, teacher=self.teacher_a.pk)
        self._save(self.section_b, day=1, subject=self.eng.pk, teacher=self.teacher_b.pk)
        response = self._save(
            self.section_b, day=2, subject=self.eng.pk, teacher=self.teacher_a.pk, also=["0"]
        )
        self.assertContains(response, "Rao Teacher already teaches Class 7 A in Period 1 on Monday")
        self.assertEqual(response["HX-Retarget"], "#tt-editor")
        self.assertContains(response, f'value="{self.teacher_a.pk}" selected')
        # All or nothing for this save, and the earlier lesson is still there.
        self.assertEqual(open_timetable_for(self.section_b).timetable_slots.count(), 1)

    def test_refused_first_save_leaves_no_empty_draft(self):
        self._save(subject=self.math.pk, teacher=self.teacher_a.pk)
        self._save(self.section_b, subject=self.eng.pk, teacher=self.teacher_a.pk)
        self.assertIsNone(open_timetable_for(self.section_b))

    def test_editor_shows_who_is_busy_and_who_teaches_the_subject(self):
        TeacherSubject.objects.create(school=self.school, teacher=self.teacher_b, subject=self.eng)
        self._save(subject=self.math.pk, teacher=self.teacher_a.pk)
        page = self.client.get(self._url(self.section_b), {"subject": self.eng.pk}, HTTP_HX_REQUEST="true")
        self.assertContains(page, "Rao Teacher (in Class 7 A)")
        self.assertContains(page, "Free, teaches English")

    def test_half_filled_lesson_keeps_the_choice(self):
        response = self._save(subject=self.math.pk)
        self.assertContains(response, "Choose a teacher for Mathematics.")
        self.assertContains(response, f'value="{self.math.pk}" selected')

    def test_save_and_next_opens_the_next_class_and_skips_breaks(self):
        response = self._save(action="save_next", subject=self.math.pk, teacher=self.teacher_a.pk)
        self.assertContains(response, "Monday, Period 2")
        response = self._save(period=self.p2, action="save_next", subject=self.math.pk, teacher=self.teacher_a.pk)
        self.assertContains(response, "Tuesday, Period 1")

    def test_works_without_javascript(self):
        response = self._save(hx=False, subject=self.math.pk, teacher=self.teacher_a.pk)
        self.assertRedirects(response, reverse("timetable_section", args=[self.section_a.pk]))

    def test_copy_day_leaves_out_busy_teachers_and_says_so(self):
        set_lesson(self.section_b, self.admin, weekdays=[1], period=self.p1, subject=self.eng, teacher=self.teacher_a)
        set_lesson(self.section_a, self.admin, weekdays=[0], period=self.p1, subject=self.math, teacher=self.teacher_a)
        set_lesson(self.section_a, self.admin, weekdays=[0], period=self.p2, subject=self.eng, teacher=self.teacher_b)
        skipped = copy_day(self.section_a, self.admin, from_day=0, to_days=[1, 2])
        self.assertEqual(len(skipped), 1)
        self.assertIn("Class 7 B", skipped[0])
        self.assertEqual(open_timetable_for(self.section_a).timetable_slots.count(), 5)

    def test_other_school_cannot_be_reached(self):
        other = open_school("Other School", "other")
        with tenant_context(other):
            theirs = make_section(other, "7", "A", make_teacher(other, "X", "x@o.test", "T-X"))
        self.assertEqual(self.client.get(self._url(theirs)).status_code, 404)

    def test_teacher_cannot_edit(self):
        self.client.force_login(self.teacher_a.user)
        self.assertEqual(self._save(subject=self.math.pk, teacher=self.teacher_a.pk).status_code, 403)


class PublishTests(TimetableFixtures):
    def _lesson(self, subject=None):
        set_lesson(
            self.section_a, self.admin, weekdays=[0], period=self.p1,
            subject=subject or self.math, teacher=self.teacher_a,
        )

    def test_admin_publishes_alone_and_it_is_audited(self):
        self._lesson()
        self.client.post(reverse("timetable_section", args=[self.section_a.pk]), {"action": "publish"})
        live = live_timetable(self.section_a)
        self.assertEqual(live.published_by, self.admin)
        self.assertIsNone(live.approved_by)
        event = live.events.get(action=AuditEvent.Action.PUBLISH)
        self.assertIn("No second approver", event.note)

    def test_republish_replaces_the_old_one(self):
        self._lesson()
        first = publish_timetable_directly(open_timetable_for(self.section_a), self.admin)
        self._lesson(self.eng)
        self.assertEqual(live_timetable(self.section_a).pk, first.pk)
        publish_timetable_directly(open_timetable_for(self.section_a), self.admin)
        first.refresh_from_db()
        self.assertIsNotNone(first.superseded_at)

    def test_coordinator_must_still_be_approved(self):
        self._lesson()
        item = open_timetable_for(self.section_a)
        with self.assertRaises(PermissionDenied):
            publish_timetable_directly(item, self.coordinator)
        self.client.force_login(self.coordinator)
        url = reverse("timetable_section", args=[self.section_a.pk])
        self.assertContains(self.client.get(url), "Send for approval")
        self.assertEqual(self.client.post(url, {"action": "publish"}).status_code, 403)
        self.client.post(url, {"action": "submit"})
        item.refresh_from_db()
        self.assertEqual(item.state, WorkItem.State.SUBMITTED)

    def test_admin_can_publish_one_they_already_sent(self):
        self._lesson()
        item = submit(open_timetable_for(self.section_a), self.admin)
        self.assertContains(self.client.get(reverse("timetable_review")), "Publish now")
        self.client.post(reverse("timetable_review"), {"item": item.pk, "action": "publish"})
        self.assertIsNotNone(live_timetable(self.section_a))

    def test_hub_says_when_changes_are_not_published(self):
        self._lesson()
        hub = reverse("timetable")
        self.assertContains(self.client.get(hub), "Not published yet")
        publish_timetable_directly(open_timetable_for(self.section_a), self.admin)
        self._lesson(self.eng)
        self.assertContains(self.client.get(hub), "1 change not published yet")
        undo_unpublished_changes(self.section_a, self.admin)
        self.assertNotContains(self.client.get(hub), "not published yet")

    def test_school_open_on_sunday_gets_a_sunday_column(self):
        row = self.school.schoolsettings_set.get()
        row.weekly_offs = [4]
        row.save()
        self.assertEqual(working_weekdays(self.school), [0, 1, 2, 3, 5, 6])


class AttendanceInsightTests(TimetableFixtures):
    def setUp(self):
        super().setUp()
        self.aisha = make_student(self.school, self.section_a, "Aisha Rahman", "SS-1", "1")
        self.kabir = make_student(self.school, self.section_a, "Kabir Shah", "SS-2", "2")

    def _register(self, day, aisha, kabir="present"):
        item = WorkItem.objects.create(
            school=self.school, kind=WorkItem.Kind.ATTENDANCE, title="Register", section=self.section_a,
            day=day, state=WorkItem.State.PUBLISHED, created_by=self.admin,
        )
        for student, status in ((self.aisha, aisha), (self.kabir, kabir)):
            AttendanceMark.objects.create(school=self.school, work_item=item, student=student, status=status)

    def _on(self, day):
        """Freeze the school's idea of today."""
        for target in ("attendance", "attendance_report", "cover", "insights", "views.insight_views"):
            patcher = patch(f"school.{target}.school_today", return_value=day)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_full_attendance_is_100_percent_mid_month(self):
        self._on(MONDAY + timedelta(days=3))
        for day in working_days_in_range(self.school, date(2026, 11, 1), MONDAY + timedelta(days=2)):
            self._register(day, "present")
        row = build_monthly_report(self.section_a, 2026, 11)["rows"][0]
        self.assertEqual(row["percent"], 100.0)
        # Today counts only once its register is in.
        self._register(MONDAY + timedelta(days=3), "absent")
        self.assertLess(build_monthly_report(self.section_a, 2026, 11)["rows"][0]["percent"], 100)

    def test_leave_approved_for_later_days_does_not_change_the_percentage(self):
        self._on(MONDAY + timedelta(days=3))
        for day in working_days_in_range(self.school, date(2026, 11, 1), MONDAY + timedelta(days=2)):
            self._register(day, "present")
        before = build_monthly_report(self.section_a, 2026, 11)["rows"]
        # Approved leave opens a leave-only register: a mark for Aisha, none for Kabir.
        for offset in (7, 8, 9):
            item = WorkItem.objects.create(
                school=self.school, kind=WorkItem.Kind.ATTENDANCE, title="Register", section=self.section_a,
                day=MONDAY + timedelta(days=offset), state=WorkItem.State.PUBLISHED, created_by=self.admin,
                reason=LEAVE_ONLY_REASON,
            )
            AttendanceMark.objects.create(
                school=self.school, work_item=item, student=self.aisha, status="on_leave"
            )
        after = build_monthly_report(self.section_a, 2026, 11)["rows"]
        for old, new in zip(before, after, strict=True):
            with self.subTest(new["student"].full_name):
                self.assertEqual(new["percent"], 100.0)
                self.assertEqual(new["effective_days"], old["effective_days"])
                self.assertEqual((new["on_leave"], new["leave_only_unmarked"]), (0, 0))
                summary = student_month(new["student"], 2026, 11)["summary"]
                self.assertEqual(summary["percent"], new["percent"])
        # The day grid still shows the leave that is coming.
        codes = {cell["day"]: cell["code"] for cell in after[0]["grid"]}
        self.assertEqual(codes[MONDAY + timedelta(days=7)], "on_leave")

    def test_student_page_and_class_report_agree(self):
        self._on(date(2026, 12, 5))
        self._register(MONDAY, "absent")
        self._register(MONDAY + timedelta(days=1), "late")
        self._register(MONDAY + timedelta(days=2), "on_leave")
        row = next(
            r for r in build_monthly_report(self.section_a, 2026, 11)["rows"] if r["student"] == self.aisha
        )
        self.assertEqual(student_month(self.aisha, 2026, 11)["summary"]["percent"], row["percent"])
        page = self.client.get(reverse("student_attendance", args=[self.aisha.pk]), {"month": "2026-11"})
        self.assertContains(page, "att-absent")
        self.assertContains(page, "November 2026")

    def test_often_absent_uses_submitted_registers_only(self):
        self._on(MONDAY + timedelta(days=4))
        for offset in range(3):
            self._register(MONDAY + timedelta(days=offset), "absent")
        rows = often_absent(self.school)
        self.assertEqual([(r["student"], r["absent"], r["streak"]) for r in rows], [(self.aisha, 3, 3)])
        self.assertEqual(often_absent(self.school, class_teacher=self.teacher_b), [])
        self.assertContains(self.client.get(reverse("absences")), "Aisha Rahman")

    def test_only_the_class_teacher_and_office_see_a_student(self):
        url = reverse("student_attendance", args=[self.aisha.pk])
        parent = make_user(self.school, "P", "p@x.test", User.Role.PARENT)
        for user, code in ((self.teacher_a.user, 200), (self.coordinator, 200), (self.teacher_b.user, 404), (parent, 403)):
            self.client.force_login(user)
            self.assertEqual(self.client.get(url).status_code, code, user)

    def test_bad_month_is_not_found(self):
        url = reverse("student_attendance", args=[self.aisha.pk])
        for month in ("abc", "2026-13", "1999-01", "2999-01"):
            self.assertEqual(self.client.get(url, {"month": month}).status_code, 404, month)

    def test_lessons_needing_cover(self):
        self._on(MONDAY)
        set_lesson(self.section_a, self.admin, weekdays=[0], period=self.p1, subject=self.math, teacher=self.teacher_a)
        publish_timetable_directly(open_timetable_for(self.section_a), self.admin)
        self.assertEqual(lessons_needing_cover(self.school, MONDAY)["rows"], [])
        LeaveRequest.objects.create(
            school=self.school, kind=LeaveRequest.Kind.TEACHER, status=LeaveRequest.Status.APPROVED,
            teacher=self.teacher_a, from_date=MONDAY, to_date=MONDAY, reason="Private reason",
            submitted_by=self.teacher_a.user,
        )
        (row,) = lessons_needing_cover(self.school, MONDAY)["rows"]
        self.assertEqual([r["teacher"] for r in row["others"]], [self.teacher_b])
        page = self.client.get(reverse("substitutions"), {"day": MONDAY.isoformat()})
        self.assertContains(page, "Mehta Teacher")
        self.assertNotContains(page, "Private reason")

    def test_teacher_sees_every_class_they_teach(self):
        set_lesson(self.section_b, self.admin, weekdays=[0], period=self.p1, subject=self.math, teacher=self.teacher_a)
        publish_timetable_directly(open_timetable_for(self.section_b), self.admin)
        self.client.force_login(self.teacher_a.user)
        page = self.client.get(reverse("my_classes"))
        self.assertContains(page, "Class 7 B")
        self.assertContains(page, "1 lesson a week")

    def test_fast_working_days_match_the_day_rules(self):
        for name, kind, start, end in (
            ("Diwali", CalendarEntry.EntryType.HOLIDAY, date(2026, 11, 9), date(2026, 11, 11)),
            ("Extra", CalendarEntry.EntryType.SPECIAL_WORKING, date(2026, 11, 11), date(2026, 11, 11)),
            ("Sunday class", CalendarEntry.EntryType.SPECIAL_WORKING, date(2026, 11, 22), date(2026, 11, 22)),
        ):
            CalendarEntry.objects.create(school=self.school, name=name, entry_type=kind, start_date=start, end_date=end)
        month = [date(2026, 11, d) for d in range(1, 31)]
        self.assertEqual(
            working_days_in_range(self.school, month[0], month[-1]),
            [d for d in month if day_status(self.school, d)["working"]],
        )


class AttendanceFromMenuTests(TimetableFixtures):
    def test_submitting_from_the_attendance_menu_page_saves(self):
        teacher = make_teacher(self.school, "Menu Teacher", "menu@sunrise.test", "MENU1")
        section = make_section(self.school, "9", "C", teacher)
        student = make_student(self.school, section, "Menu Child", "SS-9", "1")
        self.client.force_login(teacher.user)
        with patch("school.attendance.is_working_day", return_value=True), patch(
            "school.views.attendance.day_status", return_value={"working": True, "label": ""}
        ):
            page = self.client.get(reverse("attendance"))
            self.assertContains(page, "attendance-mark-form")
            self.client.post(reverse("attendance"), {"action": "submit", f"status-{student.pk}": "absent"})
        item = WorkItem.objects.get(section=section, kind=WorkItem.Kind.ATTENDANCE)
        self.assertEqual(item.state, WorkItem.State.PUBLISHED)
        self.assertEqual(item.attendance_marks.get().status, "absent")


class NoBlockedScriptsTests(SimpleTestCase):
    def test_templates_have_no_script_the_security_policy_blocks(self):
        """script-src 'self' silently kills inline scripts, so a button using one looks fine and does nothing."""
        import re

        bad = re.compile(r"""\son[a-z]+\s*=\s*["']|javascript:|<script(?![^>]*\ssrc=)""", re.I)
        found = [
            str(path)
            for path in Path(settings.BASE_DIR, "templates").rglob("*.html")
            if bad.search(path.read_text())
        ]
        self.assertEqual(found, [])
