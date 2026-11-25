"""Phase 4a part 2: calendar, monthly report, approval modes, late arrival, errors."""

from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from school.attendance import child_mark, ensure_register, section_status, waiting_count
from school.attendance_report import build_monthly_report, report_csv
from school.calendar import (
    create_calendar_entry,
    day_status,
    is_working_day,
    update_weekly_offs,
)
from school.models import (
    AttendanceMark,
    CalendarEntry,
    School,
    SchoolAuditEvent,
    SchoolSettings,
    Student,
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
from school.tenancy import tenant_context
from workflow.models import AuditEvent, WorkItem
from workflow.services import (
    WorkflowError,
    apply_direct_correction,
    record_late_arrival,
    request_correction,
    submit,
)
from workflow import rules


IST = ZoneInfo("Asia/Kolkata")


def at_on(day, hour, minute=0):
    return timezone.make_aware(datetime(day.year, day.month, day.day, hour, minute), IST)


@override_settings(TIME_ZONE="Asia/Kolkata")
class CalendarTests(OfficeCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.create(school=self.school)

    def test_weekly_off_and_holiday_and_special_working(self):
        sunday = date(2026, 11, 22)  # Sunday
        self.assertFalse(is_working_day(self.school, sunday))
        self.assertEqual(day_status(self.school, sunday)["reason"], "weekly_off")

        holiday = create_calendar_entry(
            self.school,
            self.admin,
            name="Foundation Day",
            entry_type=CalendarEntry.EntryType.HOLIDAY,
            start_date=date(2026, 11, 24),
            end_date=date(2026, 11, 25),
        )
        self.assertFalse(is_working_day(self.school, date(2026, 11, 24)))
        self.assertFalse(is_working_day(self.school, date(2026, 11, 25)))
        self.assertEqual(day_status(self.school, date(2026, 11, 24))["label"], "Foundation Day")

        create_calendar_entry(
            self.school,
            self.admin,
            name="Catch-up Saturday",
            entry_type=CalendarEntry.EntryType.SPECIAL_WORKING,
            start_date=date(2026, 11, 22),
        )
        self.assertTrue(is_working_day(self.school, sunday))
        self.assertTrue(
            SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.CALENDAR_CREATE).exists()
        )
        self.assertEqual(holiday.school_id, self.school.pk)

    def test_school_isolation_for_calendar(self):
        from school.models import User

        other = open_school("Other", "other")
        with tenant_context(other):
            SchoolSettings.objects.create(school=other)
            other_admin = make_user(other, "Other Admin", "oa@x.test", User.Role.ADMIN)
            create_calendar_entry(
                other,
                other_admin,
                name="Other Holiday",
                entry_type=CalendarEntry.EntryType.HOLIDAY,
                start_date=date(2026, 12, 1),
            )
        self.assertTrue(is_working_day(self.school, date(2026, 12, 1)))
        with tenant_context(self.school):
            self.assertEqual(CalendarEntry.objects.count(), 0)

    def test_register_blocked_on_non_working_day(self):
        teacher = make_teacher(self.school, "Ananya", "a@x.test", "T-1")
        section = make_section(self.school, "6", "A", teacher)
        make_student(self.school, section, "Aisha", "SS-1")
        sunday = date(2026, 11, 22)
        with self.assertRaises(WorkflowError):
            ensure_register(teacher.user, section, sunday)

    def test_board_and_parent_and_waiting_respect_calendar(self):
        teacher = make_teacher(self.school, "Ananya", "a@x.test", "T-1")
        section = make_section(self.school, "6", "A", teacher)
        section.student_count = 1
        make_student(self.school, section, "Aisha", "SS-1")
        today = timezone.localdate()
        create_calendar_entry(
            self.school,
            self.admin,
            name="Sports Day",
            entry_type=CalendarEntry.EntryType.HOLIDAY,
            start_date=today,
        )
        status = section_status(section, today, None, None)
        self.assertIn("Holiday", status["label"])
        self.assertFalse(status["missing_after_cutoff"])
        self.assertEqual(waiting_count(self.school, today), 0)
        from school.models import ParentLink, User

        parent = make_user(self.school, "Meera", "m@x.test", User.Role.PARENT)
        student = Student.objects.get(admission_number="SS-1")
        ParentLink.objects.create(school=self.school, parent=parent, student=student)
        mark = child_mark(student, today)
        self.assertIn("No school today", mark["word"])
        self.assertIn("Sports Day", mark["word"])

    def test_weekly_offs_audited(self):
        update_weekly_offs(self.school, self.admin, [5, 6])  # Sat+Sun
        event = SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.SETTINGS_CHANGE).latest("pk")
        self.assertEqual(event.old_value["weekly_offs"], [6])
        self.assertEqual(event.new_value["weekly_offs"], [5, 6])


@override_settings(TIME_ZONE="Asia/Kolkata")
class ReportTests(OfficeCase):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.create(school=self.school)
        self.teacher = make_teacher(self.school, "Ananya", "a@x.test", "T-1")
        self.section = make_section(self.school, "6", "A", self.teacher)
        self.s1 = make_student(self.school, self.section, "Aisha", "SS-1", "1")
        self.s2 = make_student(self.school, self.section, "Vihaan", "SS-2", "2")

    def _live(self, day, statuses):
        with patch("django.utils.timezone.now", return_value=at_on(day, 9)):
            item = ensure_register(self.teacher.user, self.section, day)
            from workflow.services import edit_attendance_marks

            edit_attendance_marks(item, self.teacher.user, statuses)
            return submit(item, self.teacher.user)

    def test_report_uses_live_only_and_csv_matches(self):
        day = date(2026, 11, 23)  # Monday
        live = self._live(
            day,
            {
                self.s1.pk: AttendanceMark.Status.PRESENT,
                self.s2.pk: AttendanceMark.Status.ABSENT,
            },
        )
        # Superseded revision must not count.
        with patch("django.utils.timezone.now", return_value=at_on(day, 12)):
            correction = request_correction(live, self.teacher.user, "Fix Vihaan")
            from workflow.services import edit_attendance_marks, approve

            edit_attendance_marks(
                correction,
                self.teacher.user,
                {
                    self.s1.pk: AttendanceMark.Status.PRESENT,
                    self.s2.pk: AttendanceMark.Status.LATE,
                },
            )
            submit(correction, self.teacher.user)
            from school.models import User

            coordinator = make_user(self.school, "Neha", "n@x.test", User.Role.COORDINATOR)
            approve(correction, coordinator)

        report = build_monthly_report(self.section, 2026, 11)
        row2 = next(r for r in report["rows"] if r["student"].pk == self.s2.pk)
        self.assertEqual(row2["late"], 1)
        self.assertEqual(row2["absent"], 0)
        csv_text = report_csv(report)
        self.assertTrue(csv_text.startswith("\ufeff"))
        self.assertIn("Vihaan", csv_text)
        self.assertIn("Late", csv_text)

        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("attendance_report", args=[self.section.pk]) + "?year=2026&month=11"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Vihaan")
        before = SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.REPORT_EXPORT).count()
        csv_resp = self.client.get(
            reverse("attendance_report_csv", args=[self.section.pk]) + "?year=2026&month=11"
        )
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("text/csv", csv_resp["Content-Type"])
        self.assertEqual(
            SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.REPORT_EXPORT).count(),
            before + 1,
        )

    def test_report_access_and_cross_school_404(self):
        from school.models import User

        parent = make_user(self.school, "Meera", "m@x.test", User.Role.PARENT)
        self.client.force_login(parent)
        self.assertEqual(
            self.client.get(reverse("attendance_report", args=[self.section.pk])).status_code,
            403,
        )
        other = open_school("Other", "other2")
        with tenant_context(other):
            SchoolSettings.objects.create(school=other)
            t = make_teacher(other, "X", "x@o.test", "T-9")
            sec = make_section(other, "6", "A", t)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("attendance_report", args=[sec.pk])).status_code, 404)

        other_teacher = make_teacher(self.school, "Rohan", "r@x.test", "T-2")
        other_section = make_section(self.school, "6", "B", other_teacher)
        self.client.force_login(other_teacher.user)
        self.assertEqual(
            self.client.get(reverse("attendance_report", args=[self.section.pk])).status_code,
            404,
        )


@override_settings(TIME_ZONE="Asia/Kolkata")
class ApprovalAndLateTests(OfficeCase):
    def setUp(self):
        super().setUp()
        self.settings = SchoolSettings.objects.create(school=self.school)
        self.teacher = make_teacher(self.school, "Ananya", "a@x.test", "T-1")
        from school.models import User

        self.coordinator = make_user(self.school, "Neha", "n@x.test", User.Role.COORDINATOR)
        self.section = make_section(self.school, "6", "A", self.teacher)
        self.s1 = make_student(self.school, self.section, "Aisha", "SS-1", "1")
        self.s2 = make_student(self.school, self.section, "Vihaan", "SS-2", "2")

    def _submit_live(self, day, statuses):
        with patch("django.utils.timezone.now", return_value=at_on(day, 9)):
            item = ensure_register(self.teacher.user, self.section, day)
            from workflow.services import edit_attendance_marks

            edit_attendance_marks(item, self.teacher.user, statuses)
            return submit(item, self.teacher.user)

    def test_relaxed_direct_correction_and_strict_blocks(self):
        day = timezone.localdate()
        if day.weekday() == 6:
            day = day - timedelta(days=1)
        live = self._submit_live(
            day,
            {
                self.s1.pk: AttendanceMark.Status.PRESENT,
                self.s2.pk: AttendanceMark.Status.ABSENT,
            },
        )
        with patch("django.utils.timezone.now", return_value=at_on(day, 12)):
            with self.assertRaises(WorkflowError):
                apply_direct_correction(
                    live,
                    self.coordinator,
                    {
                        self.s1.pk: AttendanceMark.Status.PRESENT,
                        self.s2.pk: AttendanceMark.Status.LATE,
                    },
                    "Office fix",
                )
            self.settings.approval_mode = SchoolSettings.ApprovalMode.RELAXED
            self.settings.save()
            revised = apply_direct_correction(
                live,
                self.coordinator,
                {
                    self.s1.pk: AttendanceMark.Status.PRESENT,
                    self.s2.pk: AttendanceMark.Status.LATE,
                },
                "Office fix",
            )
        self.assertEqual(revised.state, WorkItem.State.PUBLISHED)
        self.assertIn("Direct correction, no second approver", revised.reason)
        self.assertTrue(
            revised.events.filter(note__icontains="Direct correction, no second approver").exists()
        )
        # Teacher requests still need approval in relaxed mode.
        with patch("django.utils.timezone.now", return_value=at_on(day, 12, 30)):
            correction = request_correction(revised, self.teacher.user, "Teacher fix")
            from workflow.services import edit_attendance_marks

            edit_attendance_marks(
                correction,
                self.teacher.user,
                {
                    self.s1.pk: AttendanceMark.Status.LATE,
                    self.s2.pk: AttendanceMark.Status.LATE,
                },
            )
            submitted = submit(correction, self.teacher.user)
            self.assertEqual(submitted.state, WorkItem.State.SUBMITTED)

    def test_only_admin_changes_approval_mode(self):
        from school.models import User

        self.client.force_login(self.coordinator)
        response = self.client.post(
            reverse("settings"),
            {
                "action": "attendance_settings",
                "attendance_edit_cutoff": "11:00",
                "late_arrival_until": "14:00",
                "approval_mode": "relaxed",
            },
        )
        self.settings.refresh_from_db()
        self.assertEqual(self.settings.approval_mode, "strict")

        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("settings"),
            {
                "action": "attendance_settings",
                "attendance_edit_cutoff": "11:00",
                "late_arrival_until": "14:00",
                "approval_mode": "relaxed",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.settings.refresh_from_db()
        self.assertEqual(self.settings.approval_mode, "relaxed")
        event = SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.SETTINGS_CHANGE).latest("pk")
        self.assertEqual(event.old_value["approval_mode"], "strict")
        self.assertEqual(event.new_value["approval_mode"], "relaxed")

    def test_one_tap_approve_badge_and_requester_blocked(self):
        day = timezone.localdate()
        if day.weekday() == 6:
            day = day - timedelta(days=1)
        live = self._submit_live(
            day,
            {
                self.s1.pk: AttendanceMark.Status.PRESENT,
                self.s2.pk: AttendanceMark.Status.ABSENT,
            },
        )
        with patch("django.utils.timezone.now", return_value=at_on(day, 12)):
            correction = request_correction(live, self.coordinator, "Coord fix")
            from workflow.services import edit_attendance_marks

            edit_attendance_marks(
                correction,
                self.coordinator,
                {
                    self.s1.pk: AttendanceMark.Status.PRESENT,
                    self.s2.pk: AttendanceMark.Status.LATE,
                },
            )
            submit(correction, self.coordinator)

        self.client.force_login(self.coordinator)
        inbox = self.client.get(reverse("attendance_corrections"))
        self.assertContains(inbox, "Waiting for another approver")
        self.assertNotContains(inbox, 'name="action" value="approve"')

        self.client.force_login(self.admin)
        home = self.client.get(reverse("home"))
        self.assertContains(home, "nav-badge")
        approve_resp = self.client.post(
            reverse("attendance_corrections"),
            {"item": correction.pk, "action": "approve"},
        )
        self.assertEqual(approve_resp.status_code, 302)
        correction.refresh_from_db()
        self.assertEqual(correction.state, WorkItem.State.PUBLISHED)

    def test_late_arrival_rules(self):
        day = timezone.localdate()
        if day.weekday() == 6:
            # Prefer a weekday for the register day.
            day = day - timedelta(days=1)
        live = self._submit_live(
            day,
            {
                self.s1.pk: AttendanceMark.Status.ABSENT,
                self.s2.pk: AttendanceMark.Status.PRESENT,
            },
        )
        # Before late_arrival_until, after cutoff.
        with patch("django.utils.timezone.now", return_value=at_on(day, 12, 30)):
            revised = record_late_arrival(live, self.teacher.user, self.s1, "Traffic")
        mark = AttendanceMark.objects.get(work_item=revised, student=self.s1)
        self.assertEqual(mark.status, AttendanceMark.Status.LATE)
        self.assertIn(f"Late arrival: {self.s1.full_name}", revised.reason)
        self.assertTrue(
            revised.events.filter(note__startswith=f"Late arrival: {self.s1.full_name}").exists()
        )
        live.refresh_from_db()
        self.assertIsNotNone(live.superseded_at)

        # Parent sees Late.
        from school.models import ParentLink, User

        parent = make_user(self.school, "Meera", "m@x.test", User.Role.PARENT)
        ParentLink.objects.create(school=self.school, parent=parent, student=self.s1)
        self.assertEqual(child_mark(self.s1, day)["word"], "Late")

        # After limit refused.
        live2 = revised
        with patch("django.utils.timezone.now", return_value=at_on(day, 15)):
            with self.assertRaises(WorkflowError):
                record_late_arrival(live2, self.teacher.user, self.s2)

        # Other transition refused (Present → Late).
        with patch("django.utils.timezone.now", return_value=at_on(day, 12, 45)):
            # Need a fresh live with s2 absent... use apply after re-fetch
            live2.refresh_from_db()
            with self.assertRaises(WorkflowError):
                record_late_arrival(live2, self.teacher.user, self.s2, "")

        # Other teacher's class refused.
        other = make_teacher(self.school, "Rohan", "r@x.test", "T-2")
        with patch("django.utils.timezone.now", return_value=at_on(day, 12, 50)):
            with self.assertRaises(Exception):
                record_late_arrival(live2, other.user, self.s1)

        # Read-only school blocks.
        self.school.paid_until = timezone.localdate() - timedelta(days=1)
        self.school.save(update_fields=["paid_until"])
        with patch("django.utils.timezone.now", return_value=at_on(day, 12, 55)):
            with self.assertRaises(WorkflowError):
                record_late_arrival(live2, self.teacher.user, self.s1)


@override_settings(TIME_ZONE="Asia/Kolkata")
class ErrorPageTests(OfficeCase):
    def test_403_404_have_no_internals(self):
        from school.models import User

        teacher = make_teacher(self.school, "Ananya", "a@x.test", "T-1")
        self.client.force_login(teacher.user)
        response = self.client.get(reverse("students"))
        self.assertEqual(response.status_code, 403)
        body = response.content.decode()
        self.assertIn("Contact your school office", body)
        self.assertIn("Back", body)
        self.assertNotIn("Traceback", body)
        self.assertNotIn("PermissionDenied", body)
        self.assertNotIn("school.views", body)

        missing = self.client.get("/no-such-page-for-audit/")
        self.assertEqual(missing.status_code, 404)
        body = missing.content.decode()
        self.assertIn("Contact your school office", body)
        self.assertNotIn("Traceback", body)
        self.assertNotIn("Resolver404", body)
