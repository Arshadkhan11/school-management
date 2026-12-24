"""Role and flow fixes: sandbox gating, cover, archive, create, approvers, management."""

from datetime import datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from school.access import can_open_styleguide, can_open_workflow_sandbox, eligible_approvers
from school.attendance import ensure_register, live_version
from school.models import ParentLink, SchoolSettings, Section, Student, Teacher, User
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
from workflow.services import WorkflowError, approve, edit_attendance_marks, request_correction, submit


@override_settings(TIME_ZONE="Asia/Kolkata")
class RoleFlowCase(TestCase):
    def setUp(self):
        self.school = open_school()
        self._tenant = tenant_context(self.school)
        self._tenant.__enter__()
        self.addCleanup(self._tenant.__exit__, None, None, None)
        self.client.defaults["HTTP_HOST"] = "sample.localhost"
        SchoolSettings.objects.create(school=self.school, attendance_edit_cutoff=time(11, 0))
        self.admin = make_user(self.school, "Aditi Sharma", "aditi@sampleschool.edu.in", User.Role.ADMIN)
        self.other_admin = make_user(
            self.school, "Ravi Menon", "ravi@sampleschool.edu.in", User.Role.ADMIN, username="A900001"
        )
        self.coordinator = make_user(
            self.school, "Neha Kapoor", "neha@sampleschool.edu.in", User.Role.COORDINATOR
        )
        self.management = make_user(
            self.school, "Office Mgmt", "mgmt@sampleschool.edu.in", User.Role.MANAGEMENT
        )
        self.teacher = make_teacher(self.school, "Ananya Iyer", "ananya@sampleschool.edu.in", "T-101")
        self.section = make_section(self.school, "6", "A", self.teacher)
        self.aisha = make_student(self.school, self.section, "Aisha Rahman", "SS-1", "1")
        self.day = timezone.localdate()


@override_settings(DEBUG=False)
class SandboxGatingTests(RoleFlowCase):
    def test_school_users_lose_sandbox_and_styleguide_in_production(self):
        for user in (self.admin, self.coordinator, self.teacher.user, self.management):
            self.assertFalse(can_open_workflow_sandbox(user), user.role)
            self.assertFalse(can_open_styleguide(user), user.role)
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse("workflow_sandbox")).status_code, 403)
            self.assertEqual(self.client.get(reverse("styleguide")).status_code, 403)
            home = self.client.get(reverse("home"))
            self.assertNotContains(home, "Workflow sandbox")
            self.assertNotContains(home, "Styleguide")

    @override_settings(DEBUG=True)
    def test_admin_sees_sandbox_when_debug_is_on(self):
        self.assertTrue(can_open_workflow_sandbox(self.admin))
        self.assertTrue(can_open_styleguide(self.admin))
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("workflow_sandbox")).status_code, 200)
        self.assertEqual(self.client.get(reverse("styleguide")).status_code, 200)
        home = self.client.get(reverse("home"))
        self.assertContains(home, "Workflow sandbox")
        self.assertContains(home, "Styleguide")

    @override_settings(DEBUG=True)
    def test_teacher_and_coordinator_never_get_sandbox_even_in_debug(self):
        for user in (self.teacher.user, self.coordinator):
            self.assertFalse(can_open_workflow_sandbox(user))
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse("workflow_sandbox")).status_code, 403)


class CoverTests(RoleFlowCase):
    def test_coordinator_mark_as_cover_goes_live_and_blocks_class_teacher_edit(self):
        self.client.force_login(self.coordinator)
        page = self.client.get(reverse("attendance_section", args=[self.section.pk]))
        self.assertContains(page, "Mark as cover")
        opened = self.client.post(
            reverse("attendance_section", args=[self.section.pk]),
            {"action": "mark_cover", "cover_reason": "Class teacher on leave today."},
            follow=True,
        )
        self.assertContains(opened, "Cover register opened")
        item = WorkItem.objects.get(section=self.section, day=self.day, kind=WorkItem.Kind.ATTENDANCE)
        self.assertEqual(item.cover_for_id, self.teacher.pk)
        self.assertEqual(item.cover_reason, "Class teacher on leave today.")
        statuses = {
            self.aisha.pk: "absent",
        }
        # Section only has Aisha in this test school setup? Wait we only made aisha.
        item = edit_attendance_marks(item, self.coordinator, statuses)
        item = submit(item, self.coordinator)
        self.assertEqual(item.state, WorkItem.State.PUBLISHED)
        expected = f"Marked by {self.coordinator.full_name} as cover for {self.teacher.user.full_name}"
        note = item.events.filter(action=AuditEvent.Action.SUBMIT).latest("pk").note
        self.assertIn(expected, note)
        self.assertEqual(item.cover_label, expected)
        # Class teacher cannot edit after cover submit.
        with self.assertRaises(PermissionDenied):
            edit_attendance_marks(item, self.teacher.user, {self.aisha.pk: "present"})
        # Correction is still allowed for the class teacher (after the edit cutoff).
        after_cutoff = timezone.make_aware(
            datetime(self.day.year, self.day.month, self.day.day, 11, 30),
            ZoneInfo("Asia/Kolkata"),
        )
        with patch("workflow.services.timezone.now", return_value=after_cutoff):
            correction = request_correction(item, self.teacher.user, "Aisha was present.")
        self.assertEqual(correction.supersedes_id, item.pk)

    def test_cover_requires_a_reason(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("attendance_section", args=[self.section.pk]),
            {"action": "mark_cover", "cover_reason": ""},
        )
        self.assertContains(response, "Say why you are marking this as cover.")
        self.assertFalse(
            WorkItem.objects.filter(section=self.section, day=self.day, cover_for__isnull=False).exists()
        )


class ArchiveTests(RoleFlowCase):
    def test_archive_and_restore_student_hides_from_active_lists_and_registers(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("student_archive", args=[self.aisha.pk]))
        self.aisha.refresh_from_db()
        self.assertIsNotNone(self.aisha.archived_at)
        listing = self.client.get(reverse("students"))
        self.assertContains(listing, "No students on the roll yet")
        self.assertNotIn(b"cell-strong", listing.content)  # no student name cells
        self.assertTrue(Student.objects.filter(pk=self.aisha.pk).exists())
        # New register does not include archived students.
        self.client.force_login(self.teacher.user)
        item = ensure_register(self.teacher.user, self.section, self.day)
        self.assertEqual(item.attendance_marks.count(), 0)
        self.client.force_login(self.admin)
        self.client.post(reverse("student_restore", args=[self.aisha.pk]))
        self.aisha.refresh_from_db()
        self.assertIsNone(self.aisha.archived_at)

    def test_cannot_archive_section_with_open_register(self):
        self.client.force_login(self.teacher.user)
        ensure_register(self.teacher.user, self.section, self.day)
        self.client.force_login(self.admin)
        response = self.client.post(reverse("section_archive", args=[self.section.pk]), follow=True)
        self.assertContains(response, "open register")
        self.section.refresh_from_db()
        self.assertIsNone(self.section.archived_at)

    def test_no_hard_delete_urls_in_ui(self):
        self.client.force_login(self.admin)
        edit = self.client.get(reverse("student_edit", args=[self.aisha.pk]))
        self.assertContains(edit, "Archive this student")
        self.assertNotContains(edit, "Remove this student")
        self.assertNotContains(edit, "/delete/")


class AdminCreateTests(RoleFlowCase):
    def test_admin_creates_teacher_with_generated_username_and_temp_password(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("teacher_create"),
            {
                "full_name": "Priya Nair",
                "employee_code": "T-200",
                "email": "priya@sampleschool.edu.in",
                "phone": "9000000111",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Copy this now")
        teacher = Teacher.objects.get(employee_code="T-200")
        self.assertRegex(teacher.user.username, r"^T\d{6}$")
        self.assertTrue(teacher.user.must_change_password)
        self.assertContains(response, teacher.user.username)
        password = response.context["password"]
        self.assertTrue(teacher.user.check_password(password))
        # Password is not stored in plain text on the user.
        self.assertNotEqual(teacher.user.password, password)

    def test_admin_creates_parent_with_generated_credentials(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("parent_create"),
            {
                "full_name": "Meera Kulkarni",
                "email": "meera@sampleschool.edu.in",
                "students": [self.aisha.pk],
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Copy this now")
        parent = User.objects.get(email="meera@sampleschool.edu.in")
        self.assertRegex(parent.username, r"^P\d{6}$")
        self.assertTrue(parent.must_change_password)
        self.assertTrue(ParentLink.objects.filter(parent=parent, student=self.aisha).exists())
        self.assertTrue(parent.check_password(response.context["password"]))


class ApproverTests(RoleFlowCase):
    def _live_register(self):
        item = ensure_register(self.teacher.user, self.section, self.day)
        item = edit_attendance_marks(item, self.teacher.user, {self.aisha.pk: "absent"})
        return submit(item, self.teacher.user)

    def _past_cutoff(self, live):
        """Force the live register past its edit window so a correction is required."""
        live.edit_until = timezone.now() - timedelta(minutes=5)
        live.save(update_fields=["edit_until"])
        return live

    def test_requester_cannot_approve_own_correction_and_message_when_none_eligible(self):
        live = self._past_cutoff(self._live_register())
        correction = request_correction(live, self.admin, "Office spotted a miss.")
        correction = edit_attendance_marks(correction, self.admin, {self.aisha.pk: "present"})
        correction = submit(correction, self.admin)
        self.assertEqual(
            set(eligible_approvers(correction).values_list("pk", flat=True)),
            {self.other_admin.pk, self.coordinator.pk},
        )
        # Drop every other reviewer so nobody is left.
        self.other_admin.is_active = False
        self.other_admin.save(update_fields=["is_active"])
        self.coordinator.is_active = False
        self.coordinator.save(update_fields=["is_active"])
        self.assertEqual(list(eligible_approvers(correction)), [])
        self.client.force_login(self.admin)
        inbox = self.client.get(reverse("attendance_corrections"))
        self.assertContains(inbox, "No eligible approver")
        self.assertNotContains(inbox, 'value="approve"')
        with self.assertRaises(WorkflowError):
            approve(correction, self.admin)

    def test_another_admin_can_approve_admin_requested_correction(self):
        live = self._past_cutoff(self._live_register())
        correction = request_correction(live, self.admin, "Fix roll 1.")
        correction = edit_attendance_marks(correction, self.admin, {self.aisha.pk: "late"})
        correction = submit(correction, self.admin)
        approved = approve(correction, self.other_admin)
        self.assertEqual(approved.state, WorkItem.State.PUBLISHED)
        self.assertEqual(approved.approved_by_id, self.other_admin.pk)


class ManagementTests(RoleFlowCase):
    def test_management_dashboard_is_read_only_attendance_board(self):
        item = ensure_register(self.teacher.user, self.section, self.day)
        edit_attendance_marks(item, self.teacher.user, {self.aisha.pk: "absent"})
        submit(item, self.teacher.user)
        self.client.force_login(self.management)
        home = self.client.get(reverse("home"))
        self.assertContains(home, "Read only")
        self.assertContains(home, "Class 6 A")
        self.assertContains(home, "Submitted (live)")
        self.assertContains(home, "View")
        self.assertNotContains(home, "Users")
        board = self.client.get(reverse("attendance"))
        self.assertContains(board, "Read only")
        sheet = self.client.get(reverse("attendance_section", args=[self.section.pk]))
        self.assertEqual(sheet.status_code, 200)
        self.assertNotContains(sheet, "Submit today's attendance")
        self.assertNotContains(sheet, "Mark as cover")
        denied = self.client.post(
            reverse("attendance_section", args=[self.section.pk]),
            {"action": "submit", f"status-{self.aisha.pk}": "absent"},
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(self.client.get(reverse("students")).status_code, 403)
        self.assertEqual(self.client.get(reverse("school_users")).status_code, 403)

    def test_unpaid_banner_follows_the_subscription_not_the_role(self):
        unpaid = "changes are paused until the subscription is paid"
        urls = (reverse("attendance"), reverse("attendance_section", args=[self.section.pk]))
        for paid in (True, False):
            if not paid:
                self.school.paid_until = timezone.localdate() - timedelta(days=1)
                self.school.save()
                self.assertEqual(self.school.access_state(), self.school.Access.READ_ONLY)
            for user in (self.management, self.admin):
                self.client.force_login(user)
                for url in urls:
                    with self.subTest(paid=paid, role=user.role, url=url):
                        page = self.client.get(url)
                        (self.assertNotContains if paid else self.assertContains)(page, unpaid)
