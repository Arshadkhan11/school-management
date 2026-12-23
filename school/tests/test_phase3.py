"""Attendance on the Phase 2 workflow."""

from datetime import datetime, time, timedelta
from unittest.mock import patch

from django.contrib.auth.hashers import make_password
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from school.attendance import child_mark, ensure_register, live_version, submitted_after_cutoff
from school.models import AttendanceMark, ParentLink, School, SchoolSettings, User
from school.tenancy import tenant_context
from school.tests.test_phase1 import (
    PASSWORD,
    make_section,
    make_student,
    make_teacher,
    make_user,
    open_school,
)
from workflow.models import AuditEvent, WorkItem
from workflow.services import (
    WorkflowError,
    approve,
    edit_attendance_marks,
    request_correction,
    submit,
)


def at_on(day, hour, minute=0, second=0):
    moment = datetime(day.year, day.month, day.day, hour, minute, second)
    return timezone.make_aware(moment, timezone.get_current_timezone())


@override_settings(TIME_ZONE="Asia/Kolkata")
class AttendanceWorkflowTests(TestCase):
    def setUp(self):
        self.school = open_school()
        self._tenant = tenant_context(self.school)
        self._tenant.__enter__()
        self.addCleanup(self._tenant.__exit__, None, None, None)
        self.client.defaults["HTTP_HOST"] = "sample.localhost"
        SchoolSettings.objects.create(school=self.school, attendance_edit_cutoff=time(11, 0))
        self.admin = make_user(self.school, "Aditi Sharma", "aditi@sampleschool.edu.in", User.Role.ADMIN)
        self.coordinator = make_user(
            self.school, "Neha Kapoor", "neha@sampleschool.edu.in", User.Role.COORDINATOR
        )
        self.teacher = make_teacher(self.school, "Ananya Iyer", "ananya@sampleschool.edu.in", "T-101")
        self.other_teacher = make_teacher(self.school, "Rohan Mehta", "rohan@sampleschool.edu.in", "T-102")
        self.section = make_section(self.school, "6", "A", self.teacher)
        self.other_section = make_section(self.school, "6", "B", self.other_teacher)
        self.aisha = make_student(self.school, self.section, "Aisha Rahman", "SS-1", "1")
        self.vihaan = make_student(self.school, self.section, "Vihaan Shah", "SS-2", "2")
        make_student(self.school, self.other_section, "Kabir Malhotra", "SS-3", "1")
        self.parent = make_user(self.school, "Meera Kulkarni", "meera@sampleschool.edu.in", User.Role.PARENT)
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.aisha)
        self.day = timezone.localdate()

    def _statuses(self, aisha="present", vihaan="present"):
        return {
            "action": "submit",
            f"status-{self.aisha.pk}": aisha,
            f"status-{self.vihaan.pk}": vihaan,
        }

    def test_teacher_submit_is_live_and_parent_sees_only_live(self):
        self.client.force_login(self.teacher.user)
        # Draft is not visible to the parent.
        self.client.get(reverse("attendance_section", args=[self.section.pk]))
        draft = WorkItem.objects.get(kind=WorkItem.Kind.ATTENDANCE, section=self.section, day=self.day)
        self.assertEqual(draft.state, WorkItem.State.DRAFT)
        self.client.force_login(self.parent)
        parent_page = self.client.get(reverse("attendance"))
        self.assertContains(parent_page, "Not marked yet")
        self.assertNotContains(parent_page, "Present")

        self.client.force_login(self.teacher.user)
        saved = self.client.post(
            reverse("attendance_section", args=[self.section.pk]),
            self._statuses(aisha="present", vihaan="absent"),
            follow=True,
        )
        self.assertContains(saved, "Attendance for Class 6 A is saved.")
        live = live_version(self.section, self.day)
        self.assertIsNotNone(live)
        self.assertEqual(live.state, WorkItem.State.PUBLISHED)
        self.assertTrue(live.is_live)
        self.assertEqual(AuditEvent.objects.filter(item=live).count(), live.events.count())
        self.assertTrue(live.events.filter(action=AuditEvent.Action.SUBMIT).exists())
        self.assertTrue(live.events.filter(action=AuditEvent.Action.EDIT).exists())

        self.client.force_login(self.parent)
        parent_page = self.client.get(reverse("attendance"))
        self.assertContains(parent_page, "Present")
        self.assertNotContains(parent_page, "Vihaan")
        self.assertEqual(child_mark(self.aisha, self.day)["word"], "Present")

    def test_edit_before_and_after_cutoff_boundaries(self):
        self.client.force_login(self.teacher.user)
        with patch("django.utils.timezone.now", return_value=at_on(self.day, 10, 0)):
            self.client.post(
                reverse("attendance_section", args=[self.section.pk]),
                self._statuses(aisha="present", vihaan="present"),
            )
        live = live_version(self.section, self.day)
        self.assertIsNotNone(live.edit_until)

        # 10:59:59 — still editable.
        with patch("django.utils.timezone.now", return_value=at_on(self.day, 10, 59, 59)):
            edit_attendance_marks(
                live,
                self.teacher.user,
                {self.aisha.pk: "absent", self.vihaan.pk: "present"},
            )
        live.refresh_from_db()
        self.assertEqual(
            AttendanceMark.objects.get(work_item=live, student=self.aisha).status,
            AttendanceMark.Status.ABSENT,
        )

        # 11:00:00 — refused.
        with patch("django.utils.timezone.now", return_value=at_on(self.day, 11, 0, 0)):
            with self.assertRaises(WorkflowError) as refused:
                edit_attendance_marks(
                    live,
                    self.teacher.user,
                    {self.aisha.pk: "present", self.vihaan.pk: "present"},
                )
        self.assertIn("cutoff", str(refused.exception).lower())

        # 11:00:01 — still refused.
        with patch("django.utils.timezone.now", return_value=at_on(self.day, 11, 0, 1)):
            with self.assertRaises(WorkflowError):
                edit_attendance_marks(
                    live,
                    self.teacher.user,
                    {self.aisha.pk: "late", self.vihaan.pk: "present"},
                )

    def test_correction_stays_off_live_until_approved(self):
        self.client.force_login(self.teacher.user)
        with patch("django.utils.timezone.now", return_value=at_on(self.day, 10, 0)):
            self.client.post(
                reverse("attendance_section", args=[self.section.pk]),
                self._statuses(aisha="present", vihaan="absent"),
            )
        original = live_version(self.section, self.day)

        with patch("django.utils.timezone.now", return_value=at_on(self.day, 11, 30)):
            with self.assertRaises(WorkflowError):
                request_correction(original, self.teacher.user, "")
            correction = request_correction(original, self.teacher.user, "Wrong mark for Aisha.")
            edit_attendance_marks(
                correction,
                self.teacher.user,
                {self.aisha.pk: "absent", self.vihaan.pk: "absent"},
            )
            correction = submit(correction, self.teacher.user)

        self.assertEqual(correction.state, WorkItem.State.SUBMITTED)
        self.assertEqual(live_version(self.section, self.day).pk, original.pk)
        self.client.force_login(self.parent)
        self.assertContains(self.client.get(reverse("attendance")), "Present")

        # Teachers cannot review; maker-checker also blocks the submitter.
        with self.assertRaises(PermissionDenied):
            approve(correction, self.teacher.user)
        with patch("django.utils.timezone.now", return_value=at_on(self.day, 12, 0)):
            with self.assertRaises(WorkflowError):
                request_correction(original, self.teacher.user, "Second open correction.")
            approved = approve(correction, self.coordinator)

        self.assertEqual(approved.state, WorkItem.State.PUBLISHED)
        self.assertTrue(approved.is_live)
        original.refresh_from_db()
        self.assertIsNotNone(original.superseded_at)
        self.assertFalse(original.is_live)
        self.assertEqual(live_version(self.section, self.day).pk, approved.pk)
        self.client.force_login(self.parent)
        self.assertContains(self.client.get(reverse("attendance")), "Absent")
        self.assertTrue(original.events.filter(action=AuditEvent.Action.SUPERSEDED).exists())
        self.assertTrue(correction.events.filter(action=AuditEvent.Action.CORRECTION).exists())

    def test_teacher_cannot_touch_another_section_and_parent_cannot_see_other_child(self):
        self.client.force_login(self.teacher.user)
        self.assertEqual(
            self.client.get(reverse("attendance_section", args=[self.other_section.pk])).status_code,
            404,
        )
        self.client.force_login(self.parent)
        page = self.client.get(reverse("attendance"))
        self.assertNotContains(page, "Kabir")
        self.assertNotContains(page, "Vihaan")

    def test_other_school_ids_are_404(self):
        other = open_school("Lakeview Academy", "lakeview")
        with tenant_context(other):
            SchoolSettings.objects.create(school=other)
            teacher = make_teacher(other, "Other", "o@lakeview.test", "T-9")
            section = make_section(other, "5", "B", teacher)
            student = make_student(other, section, "Other Child", "LA-1")
            parent = make_user(other, "Other Parent", "op@lakeview.test", User.Role.PARENT)
            ParentLink.objects.create(school=other, parent=parent, student=student)
            item = WorkItem.objects.create(
                school=other,
                kind=WorkItem.Kind.ATTENDANCE,
                title="Other register",
                section=section,
                day=self.day,
                state=WorkItem.State.DRAFT,
                created_by=teacher.user,
            )
        self.client.force_login(self.admin)
        self.assertEqual(
            self.client.get(reverse("attendance_section", args=[section.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse("attendance_register", args=[item.pk])).status_code,
            404,
        )

    def test_late_entry_by_admin_is_flagged_and_audited(self):
        from school.calendar import is_working_day

        past = self.day - timedelta(days=1)
        while not is_working_day(self.school, past):
            past -= timedelta(days=1)
        self.client.force_login(self.admin)
        url = reverse("attendance_section_day", args=[self.section.pk, past.isoformat()])
        opened = self.client.post(url, {"action": "open_late"}, follow=True)
        self.assertContains(opened, "Late-entry register opened.")
        item = WorkItem.objects.get(section=self.section, day=past)
        self.assertTrue(item.late_entry)
        self.assertTrue(item.events.filter(action=AuditEvent.Action.CREATE, note__icontains="Late").exists())
        saved = self.client.post(
            url,
            {
                "action": "submit",
                f"status-{self.aisha.pk}": "present",
                f"status-{self.vihaan.pk}": "on_leave",
            },
            follow=True,
        )
        self.assertContains(saved, "is saved")
        live = live_version(self.section, past)
        self.assertTrue(live.late_entry)
        self.assertEqual(live.state, WorkItem.State.PUBLISHED)

    def test_subscription_read_only_and_blocked_refuse_writes(self):
        self.client.force_login(self.teacher.user)
        with patch("django.utils.timezone.now", return_value=at_on(self.day, 10, 0)):
            self.client.post(
                reverse("attendance_section", args=[self.section.pk]),
                self._statuses(),
            )
        live = live_version(self.section, self.day)
        self.school.status = School.Status.ACTIVE
        self.school.paid_until = timezone.localdate() - timedelta(days=1)
        self.school.grace_days = 14
        self.school.save()
        self.assertEqual(self.school.access_state(), School.Access.READ_ONLY)
        with self.assertRaises(WorkflowError):
            edit_attendance_marks(
                live,
                self.teacher.user,
                {self.aisha.pk: "absent", self.vihaan.pk: "present"},
            )
        draft = WorkItem.objects.create(
            school=self.school,
            kind=WorkItem.Kind.ATTENDANCE,
            title="Read-only draft",
            section=self.other_section,
            day=self.day,
            created_by=self.other_teacher.user,
        )
        with self.assertRaises(WorkflowError):
            submit(draft, self.other_teacher.user)
        with patch("django.utils.timezone.now", return_value=at_on(self.day, 12, 0)):
            with self.assertRaises(WorkflowError):
                request_correction(live, self.teacher.user, "Fix after grace.")
        self.school.paid_until = timezone.localdate() - timedelta(days=30)
        self.school.save()
        self.assertEqual(self.school.access_state(), School.Access.BLOCKED)
        with self.assertRaises(WorkflowError):
            submit(
                WorkItem.objects.create(
                    school=self.school,
                    kind=WorkItem.Kind.ATTENDANCE,
                    title="Blocked",
                    section=self.other_section,
                    day=self.day,
                    revision=2,
                    created_by=self.other_teacher.user,
                ),
                self.other_teacher.user,
            )

    def test_edit_audit_stores_every_student_status_old_and_new(self):
        """EDIT audit JSON lists every student; display summary only shows changes."""
        self.client.force_login(self.teacher.user)
        self.client.get(reverse("attendance_section", args=[self.section.pk]))
        item = WorkItem.objects.get(section=self.section, day=self.day)
        edit_attendance_marks(
            item,
            self.teacher.user,
            {self.aisha.pk: "absent", self.vihaan.pk: "present"},
        )
        event = item.events.filter(action=AuditEvent.Action.EDIT).latest("pk")
        old_rows = event.old_value["marks"]
        new_rows = event.new_value["marks"]
        self.assertEqual({row["student_id"] for row in old_rows}, {self.aisha.pk, self.vihaan.pk})
        self.assertEqual({row["student_id"] for row in new_rows}, {self.aisha.pk, self.vihaan.pk})
        self.assertEqual(len(old_rows), 2)
        self.assertEqual(len(new_rows), 2)
        by_new = {row["student_id"]: row["status"] for row in new_rows}
        self.assertEqual(by_new[self.aisha.pk], "absent")
        self.assertEqual(by_new[self.vihaan.pk], "present")
        # Unchanged Vihaan is stored, but change_summary only mentions Aisha.
        self.assertIn("Aisha", event.change_summary)
        self.assertNotIn("Vihaan", event.change_summary)
        submitted = submit(item, self.teacher.user)
        submit_event = submitted.events.filter(action=AuditEvent.Action.SUBMIT).latest("pk")
        self.assertIn("marks", submit_event.new_value)
        self.assertEqual(len(submit_event.new_value["marks"]), 2)

    def test_new_register_marks_nobody_and_cannot_be_submitted_unchecked(self):
        self.client.force_login(self.teacher.user)
        page = self.client.get(reverse("attendance_section", args=[self.section.pk]))
        self.assertNotContains(page, " checked")
        item = WorkItem.objects.get(section=self.section, day=self.day)
        self.assertEqual(item.attendance_marks.count(), 0)
        with self.assertRaises(WorkflowError):
            submit(item, self.teacher.user)
        self.assertIsNone(live_version(self.section, self.day))

    def test_submit_audits_every_student_status(self):
        self.client.force_login(self.teacher.user)
        self.client.get(reverse("attendance_section", args=[self.section.pk]))
        item = WorkItem.objects.get(section=self.section, day=self.day)
        present = AttendanceMark.Status.PRESENT
        edit_attendance_marks(
            item, self.teacher.user, {self.aisha.pk: present, self.vihaan.pk: present}
        )
        submitted = submit(item, self.teacher.user)
        event = submitted.events.filter(action=AuditEvent.Action.SUBMIT).latest("pk")
        old_rows = event.old_value["marks"]
        new_rows = event.new_value["marks"]
        self.assertEqual(len(old_rows), 2)
        self.assertEqual(len(new_rows), 2)
        self.assertEqual({row["student_id"] for row in new_rows}, {self.aisha.pk, self.vihaan.pk})
        by_new = {row["student_id"]: row["status"] for row in new_rows}
        self.assertEqual(by_new[self.aisha.pk], AttendanceMark.Status.PRESENT)
        self.assertEqual(by_new[self.vihaan.pk], AttendanceMark.Status.PRESENT)
        by_old = {row["student_id"]: row["status"] for row in old_rows}
        self.assertEqual(by_old[self.aisha.pk], AttendanceMark.Status.PRESENT)
        self.assertEqual(by_old[self.vihaan.pk], AttendanceMark.Status.PRESENT)

    def test_coordinator_cannot_approve_own_attendance_correction(self):
        self.client.force_login(self.teacher.user)
        with patch("django.utils.timezone.now", return_value=at_on(self.day, 10, 0)):
            self.client.post(
                reverse("attendance_section", args=[self.section.pk]),
                self._statuses(aisha="present", vihaan="present"),
            )
        original = live_version(self.section, self.day)
        with patch("django.utils.timezone.now", return_value=at_on(self.day, 12, 0)):
            correction = request_correction(original, self.coordinator, "Office spotted a mistake.")
            edit_attendance_marks(
                correction,
                self.coordinator,
                {self.aisha.pk: "absent", self.vihaan.pk: "present"},
            )
            correction = submit(correction, self.coordinator)
            with self.assertRaises(WorkflowError) as refused:
                approve(correction, self.coordinator)
        self.assertIn("cannot approve", str(refused.exception).lower())
        correction.refresh_from_db()
        self.assertEqual(correction.state, WorkItem.State.SUBMITTED)
        self.assertEqual(live_version(self.section, self.day).pk, original.pk)

    def test_submitted_after_cutoff_label_on_office_and_detail(self):
        self.client.force_login(self.teacher.user)
        with patch("django.utils.timezone.now", return_value=at_on(self.day, 14, 0)):
            self.client.post(
                reverse("attendance_section", args=[self.section.pk]),
                self._statuses(aisha="present", vihaan="absent"),
            )
        live = live_version(self.section, self.day)
        self.assertTrue(submitted_after_cutoff(live))
        self.client.force_login(self.admin)
        office = self.client.get(reverse("attendance"))
        self.assertContains(office, "Submitted after cutoff")
        detail = self.client.get(reverse("attendance_register", args=[live.pk]))
        self.assertContains(detail, "Submitted after cutoff")
        # Before-cutoff submit must not show the label on that register's detail.
        with patch("django.utils.timezone.now", return_value=at_on(self.day, 10, 0)):
            early = ensure_register(self.other_teacher.user, self.other_section, self.day)
            edit_attendance_marks(
                early,
                self.other_teacher.user,
                {s.pk: AttendanceMark.Status.PRESENT for s in self.other_section.students.all()},
            )
            early = submit(early, self.other_teacher.user)
        self.assertFalse(submitted_after_cutoff(early))
        early_detail = self.client.get(reverse("attendance_register", args=[early.pk]))
        self.assertNotContains(early_detail, "Submitted after cutoff")

    def test_ensure_register_reuses_open_item_and_same_revision_is_unique(self):
        first = ensure_register(self.teacher.user, self.section, self.day)
        second = ensure_register(self.teacher.user, self.section, self.day)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(first.revision, 1)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                WorkItem.objects.create(
                    school=self.school,
                    kind=WorkItem.Kind.ATTENDANCE,
                    title="Duplicate revision",
                    section=self.section,
                    day=self.day,
                    revision=1,
                    created_by=self.teacher.user,
                )
        constraint_names = {
            constraint.name
            for constraint in WorkItem._meta.constraints
            if getattr(constraint, "name", None)
        }
        self.assertIn("one_attendance_revision_per_section_day", constraint_names)

    def test_migration_converts_legacy_sheet_shape(self):
        """Fresh migrate leaves no AttendanceSheet; live helper matches published items.

        Demo data is reseeded without legacy sheets. This check asserts the Phase 3
        schema: marks hang off WorkItems, and live_version is the published tip.
        """
        tables = connection.introspection.table_names()
        self.assertNotIn("school_attendancesheet", tables)
        self.client.force_login(self.teacher.user)
        self.client.post(
            reverse("attendance_section", args=[self.section.pk]),
            self._statuses(aisha="late", vihaan="present"),
        )
        live = live_version(self.section, self.day)
        self.assertEqual(live.attendance_marks.count(), 2)
        self.assertEqual(
            AttendanceMark.objects.get(work_item=live, student=self.aisha).status,
            AttendanceMark.Status.LATE,
        )
        self.assertEqual(live_version(self.section, self.day).pk, live.pk)


class SeedAttendanceCheck(TestCase):
    def test_seed_has_no_legacy_sheets_and_demo_logins_work(self):
        call_command("seed", "--reset")
        tables = connection.introspection.table_names()
        self.assertNotIn("school_attendancesheet", tables)
        sunrise = School.objects.get(slug="sunrise")
        with tenant_context(sunrise):
            self.assertEqual(WorkItem.objects.filter(kind=WorkItem.Kind.ATTENDANCE).count(), 0)
            self.assertEqual(AttendanceMark.objects.count(), 0)
            teacher = User.objects.get(
                username="T184220", role=User.Role.TEACHER, school=sunrise
            )
        client = Client(HTTP_HOST="sunrise.localhost")
        client.force_login(teacher)
        page = client.get(reverse("attendance"))
        self.assertEqual(page.status_code, 200)


class School0005MigrationTests(TransactionTestCase):
    """RunPython of school.0005 with real sheet data, then reverse."""

    def test_0005_forwards_converts_sheet_data_and_reverse_restores(self):
        executor = MigrationExecutor(connection)
        before = [("school", "0004_phase2b_multischool"), ("workflow", "0004_attendance_day")]
        after = [("school", "0005_attendance_on_workflow"), ("workflow", "0004_attendance_day")]
        executor.migrate(before)
        state = executor.loader.project_state(before)
        apps = state.apps
        School = apps.get_model("school", "School")
        User = apps.get_model("school", "User")
        Section = apps.get_model("school", "Section")
        Student = apps.get_model("school", "Student")
        AttendanceSheet = apps.get_model("school", "AttendanceSheet")
        AttendanceMark = apps.get_model("school", "AttendanceMark")
        school = School.objects.create(
            name="Migrate School",
            slug="migrate-school",
            status="active",
            paid_until=timezone.localdate() + timedelta(days=30),
            grace_days=14,
        )
        admin = User.objects.create(
            school=school,
            username="A900001",
            login_id="migrate-school:A900001",
            full_name="Migrate Admin",
            role="admin",
            email="migrate@example.com",
            password=make_password(PASSWORD),
        )
        section = Section.objects.create(school=school, grade="6", name="M", grade_sort=16)
        section_pk = section.pk
        student = Student.objects.create(
            school=school,
            section=section,
            full_name="Migrate Pupil",
            admission_number="MIG-1",
            roll_number="1",
        )
        day = timezone.localdate()
        when = timezone.now()
        sheet = AttendanceSheet.objects.create(
            school=school,
            section=section,
            day=day,
            submitted_at=when,
            submitted_by=admin,
        )
        AttendanceMark.objects.create(
            school=school,
            sheet=sheet,
            student=student,
            status="absent",
        )
        sheet_pk = sheet.pk
        student_pk = student.pk
        school_pk = school.pk

        executor.loader.build_graph()
        executor.migrate(after)

        WorkItem = apps.get_model("workflow", "WorkItem")  # stale; reload state
        state_after = executor.loader.project_state(after)
        apps_after = state_after.apps
        WorkItem = apps_after.get_model("workflow", "WorkItem")
        AttendanceMark = apps_after.get_model("school", "AttendanceMark")
        item = WorkItem.objects.get(school_id=school_pk, kind="attendance", day=day, revision=1)
        self.assertEqual(item.state, "published")
        self.assertEqual(item.submitted_by_id, admin.pk)
        mark = AttendanceMark.objects.get(work_item_id=item.pk, student_id=student_pk)
        self.assertEqual(mark.status, "absent")
        self.assertEqual(mark.work_item_id, item.pk)
        self.assertFalse(
            any(t == "school_attendancesheet" for t in connection.introspection.table_names())
        )

        executor.loader.build_graph()
        executor.migrate(before)
        state_back = executor.loader.project_state(before)
        apps_back = state_back.apps
        AttendanceSheet = apps_back.get_model("school", "AttendanceSheet")
        AttendanceMark = apps_back.get_model("school", "AttendanceMark")
        restored = AttendanceSheet.objects.get(school_id=school_pk, section_id=section_pk, day=day)
        self.assertEqual(restored.submitted_by_id, admin.pk)
        restored_mark = AttendanceMark.objects.get(sheet_id=restored.pk, student_id=student_pk)
        self.assertEqual(restored_mark.status, "absent")
        self.assertEqual(AttendanceSheet.objects.filter(school_id=school_pk).count(), 1)

        # Reverse keeps WorkItems. Clear them before re-applying 0005 or revision 1 collides.
        WorkItemBack = apps_back.get_model("workflow", "WorkItem")
        AuditEventBack = apps_back.get_model("workflow", "AuditEvent")
        AuditEventBack.objects.all().delete()
        WorkItemBack.objects.all().delete()

        executor.loader.build_graph()
        executor.migrate(after)
        # Drop leftover rows so TransactionTestCase can flush cleanly.
        # AuditEvent is append-only in ORM; clear with SQL like seed reset.
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM workflow_auditevent")
            cursor.execute("DELETE FROM school_attendancemark")
            cursor.execute("DELETE FROM workflow_workitem")
            cursor.execute("DELETE FROM school_student")
            cursor.execute("DELETE FROM school_section")
            cursor.execute("DELETE FROM school_user")
            cursor.execute("DELETE FROM school_school")
        # Restore the full schema for later TransactionTestCase tests.
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
