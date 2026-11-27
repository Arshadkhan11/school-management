"""Phase 7a: school-admin single and bulk user creation."""

import io
import logging
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from school.models import (
    BulkImportBatch,
    CredentialsSheet,
    ParentLink,
    School,
    SchoolAuditEvent,
    Section,
    Student,
    StudentSectionHistory,
    Subject,
    Teacher,
    User,
)
from school.people_services import (
    PeopleError,
    commit_bulk_import,
    create_login_user,
    download_credentials_sheet,
    dry_run_bulk_import,
    move_student,
    neutralize_csv_cell,
    reset_school_user_password,
    set_school_user_active,
    suggest_username,
)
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


def _csv(headers, rows):
    lines = [",".join(headers)]
    for row in rows:
        lines.append(",".join(row.get(h, "") for h in headers))
    return ("\n".join(lines) + "\n").encode("utf-8")


class SuggestAndNeutralizeTests(TestCase):
    def setUp(self):
        self.school = open_school()

    def test_suggest_username_from_name_is_unique_per_school(self):
        with tenant_context(self.school):
            first = suggest_username(self.school, User.Role.TEACHER, "Ananya Iyer")
            make_user(self.school, "Ananya Iyer", "a@x.test", User.Role.TEACHER, username=first)
            second = suggest_username(self.school, User.Role.TEACHER, "Ananya Iyer")
            self.assertNotEqual(first, second)
            self.assertTrue(first.lower().startswith("t"))

    def test_csv_injection_neutralized(self):
        self.assertEqual(neutralize_csv_cell("=cmd"), "'=cmd")
        self.assertEqual(neutralize_csv_cell("+1"), "'+1")
        self.assertEqual(neutralize_csv_cell("-1"), "'-1")
        self.assertEqual(neutralize_csv_cell("@sum"), "'@sum")
        self.assertEqual(neutralize_csv_cell("safe"), "safe")


class SingleCreateTests(OfficeCase):
    def setUp(self):
        super().setUp()
        self.client.defaults["HTTP_HOST"] = "sample.localhost"
        self.client.force_login(self.admin)
        self.section = make_section(self.school, "6", "A")
        self.subject = Subject.objects.create(school=self.school, name="Maths", code="MATH")

    def test_admin_creates_teacher_with_temp_password_and_forced_change(self):
        with tenant_context(self.school):
            result = create_login_user(
                actor=self.admin,
                school=self.school,
                role=User.Role.TEACHER,
                full_name="Rao Teacher",
                username="Trao",
                email="rao@x.test",
                employee_code="T-RAO",
                subjects=[self.subject],
                sections=[self.section],
            )
        user = result["user"]
        self.assertTrue(user.must_change_password)
        self.assertNotEqual(result["password"], user.password)
        self.assertTrue(user.check_password(result["password"]))
        self.assertTrue(
            SchoolAuditEvent.objects.filter(
                action=SchoolAuditEvent.Action.USER_CREATE, school=self.school
            ).exists()
        )
        self.section.refresh_from_db()
        self.assertEqual(self.section.class_teacher.user_id, user.pk)

    def test_duplicate_username_per_school_refused(self):
        with tenant_context(self.school):
            create_login_user(
                actor=self.admin,
                school=self.school,
                role=User.Role.COORDINATOR,
                full_name="One",
                username="Cdup",
            )
            with self.assertRaises(PeopleError):
                create_login_user(
                    actor=self.admin,
                    school=self.school,
                    role=User.Role.COORDINATOR,
                    full_name="Two",
                    username="Cdup",
                )

    def test_cannot_create_platform_role(self):
        with tenant_context(self.school):
            with self.assertRaises(PeopleError):
                create_login_user(
                    actor=self.admin,
                    school=self.school,
                    role=User.Role.PLATFORM_SUPPORT,
                    full_name="Nope",
                    username="Pnope",
                )

    def test_tenant_isolation_on_create(self):
        other = open_school(name="Other", slug="other")
        with tenant_context(self.school):
            with self.assertRaises(Exception):
                create_login_user(
                    actor=self.admin,
                    school=other,
                    role=User.Role.TEACHER,
                    full_name="Cross",
                    username="Tcross",
                )

    def test_password_never_in_audit_or_logs(self):
        logger = logging.getLogger("django")
        with mock.patch.object(logger, "info") as info, tenant_context(self.school):
            result = create_login_user(
                actor=self.admin,
                school=self.school,
                role=User.Role.PARENT,
                full_name="Meera",
                username="Pmeera",
            )
            password = result["password"]
            for call in info.call_args_list:
                self.assertNotIn(password, str(call))
            for event in SchoolAuditEvent.objects.filter(school=self.school):
                blob = f"{event.note}{event.old_value}{event.new_value}"
                self.assertNotIn(password, blob)

    def test_user_create_view_shows_password_once(self):
        response = self.client.post(
            reverse("user_create"),
            {
                "role": User.Role.COORDINATOR,
                "full_name": "Neha Kapoor",
                "username": "Cneha",
                "email": "",
                "phone": "",
                "employee_code": "",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Cneha")
        self.assertContains(response, "Give this to")


class ManagementTests(OfficeCase):
    def setUp(self):
        super().setUp()
        self.client.defaults["HTTP_HOST"] = "sample.localhost"
        self.client.force_login(self.admin)
        self.teacher = make_teacher(self.school, "Staff One", "s1@x.test", "T-1")
        self.section_a = make_section(self.school, "6", "A")
        self.section_b = make_section(self.school, "6", "B")
        self.student = make_student(self.school, self.section_a, "Aisha", "SS-1", "1")

    def test_reset_forces_change_and_audits_without_password(self):
        with tenant_context(self.school):
            password = reset_school_user_password(
                actor=self.admin, school=self.school, user=self.teacher.user
            )
        self.teacher.user.refresh_from_db()
        self.assertTrue(self.teacher.user.must_change_password)
        event = SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.USER_RESET).latest("pk")
        self.assertNotIn(password, str(event.new_value))

    def test_deactivated_user_cannot_log_in(self):
        with tenant_context(self.school):
            set_school_user_active(
                actor=self.admin, school=self.school, user=self.teacher.user, active=False
            )
        self.client.logout()
        response = self.client.post(
            reverse("login"),
            {"username": self.teacher.user.username, "password": PASSWORD},
        )
        self.assertContains(response, "That username or password is not right. Try again.")

    def test_forced_change_on_first_login(self):
        with tenant_context(self.school):
            result = create_login_user(
                actor=self.admin,
                school=self.school,
                role=User.Role.TEACHER,
                full_name="Fresh",
                username="Tfresh",
                employee_code="T-F",
            )
        self.client.logout()
        self.client.post(
            reverse("login"),
            {"username": "Tfresh", "password": result["password"]},
        )
        blocked = self.client.get(reverse("home"))
        self.assertRedirects(blocked, reverse("password_change"))

    def test_move_student_keeps_history(self):
        with tenant_context(self.school):
            move_student(
                actor=self.admin,
                school=self.school,
                student=self.student,
                to_section=self.section_b,
                roll_number="9",
            )
        self.student.refresh_from_db()
        self.assertEqual(self.student.section_id, self.section_b.pk)
        history = StudentSectionHistory.objects.get(student=self.student)
        self.assertEqual(history.from_section_id, self.section_a.pk)
        self.assertEqual(history.to_section_id, self.section_b.pk)

    def test_read_only_school_refused(self):
        self.school.paid_until = timezone.localdate() - timedelta(days=1)
        self.school.grace_days = 14
        self.school.save(update_fields=["paid_until", "grace_days"])
        self.assertEqual(self.school.access_state(), School.Access.READ_ONLY)
        response = self.client.post(
            reverse("user_create"),
            {
                "role": User.Role.TEACHER,
                "full_name": "Blocked",
                "username": "Tblock",
                "employee_code": "T-B",
            },
        )
        self.assertEqual(response.status_code, 403)


class BulkImportTests(OfficeCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.client.defaults["HTTP_HOST"] = "sample.localhost"
        self.client.force_login(self.admin)
        self.section = make_section(self.school, "6", "A")
        Subject.objects.create(school=self.school, name="Maths", code="MATH")
        self.student = make_student(self.school, self.section, "Aisha", "SS-1", "1")

    def test_dry_run_creates_nothing(self):
        content = _csv(
            ["full_name", "username", "employee_code", "email", "phone", "subject_codes", "section_labels"],
            [
                {
                    "full_name": "New Teacher",
                    "username": "Tnew",
                    "employee_code": "T-N",
                    "email": "",
                    "phone": "",
                    "subject_codes": "MATH",
                    "section_labels": "6-A",
                }
            ],
        )
        with tenant_context(self.school):
            before = User.objects.filter(school=self.school).count()
            batch = dry_run_bulk_import(
                actor=self.admin,
                school=self.school,
                kind=BulkImportBatch.Kind.TEACHERS,
                content=content,
            )
            self.assertEqual(batch.error_count, 0)
            self.assertEqual(User.objects.filter(school=self.school).count(), before)
            self.assertEqual(Teacher.objects.filter(school=self.school, employee_code="T-N").count(), 0)

    def test_bad_row_blocks_whole_file(self):
        content = _csv(
            ["full_name", "username", "employee_code", "email", "phone", "subject_codes", "section_labels"],
            [
                {
                    "full_name": "Good Teacher",
                    "username": "Tgood",
                    "employee_code": "T-G",
                    "email": "",
                    "phone": "",
                    "subject_codes": "",
                    "section_labels": "",
                },
                {
                    "full_name": "Bad Teacher",
                    "username": "Tbad",
                    "employee_code": "T-B",
                    "email": "",
                    "phone": "12",
                    "subject_codes": "",
                    "section_labels": "",
                },
            ],
        )
        with tenant_context(self.school):
            batch = dry_run_bulk_import(
                actor=self.admin,
                school=self.school,
                kind=BulkImportBatch.Kind.TEACHERS,
                content=content,
            )
            self.assertGreaterEqual(batch.error_count, 1)
            with self.assertRaises(PeopleError):
                commit_bulk_import(actor=self.admin, school=self.school, batch=batch)
            self.assertFalse(User.objects.filter(school=self.school, username="Tgood").exists())

    def test_commit_credentials_one_time_and_injection_safe(self):
        content = _csv(
            ["full_name", "username", "employee_code", "email", "phone", "subject_codes", "section_labels"],
            [
                {
                    "full_name": "=Evil",
                    "username": "Tevil",
                    "employee_code": "T-E",
                    "email": "",
                    "phone": "",
                    "subject_codes": "",
                    "section_labels": "",
                }
            ],
        )
        with tenant_context(self.school):
            batch = dry_run_bulk_import(
                actor=self.admin,
                school=self.school,
                kind=BulkImportBatch.Kind.TEACHERS,
                content=content,
            )
            result = commit_bulk_import(actor=self.admin, school=self.school, batch=batch)
            sheet = result["sheet"]
            self.assertIsNotNone(sheet)
            body = download_credentials_sheet(
                actor=self.admin, school=self.school, token=sheet.token
            )
            self.assertIn("'=Evil", body)
            with self.assertRaises(PeopleError):
                download_credentials_sheet(
                    actor=self.admin, school=self.school, token=sheet.token
                )
            sheet.refresh_from_db()
            self.assertEqual(sheet.payload, "")

    def test_skip_existing_does_not_overwrite(self):
        with tenant_context(self.school):
            create_login_user(
                actor=self.admin,
                school=self.school,
                role=User.Role.TEACHER,
                full_name="Original",
                username="Tskip",
                employee_code="T-S",
            )
        content = _csv(
            ["full_name", "username", "employee_code", "email", "phone", "subject_codes", "section_labels"],
            [
                {
                    "full_name": "Changed",
                    "username": "Tskip",
                    "employee_code": "T-S",
                    "email": "",
                    "phone": "",
                    "subject_codes": "",
                    "section_labels": "",
                }
            ],
        )
        with tenant_context(self.school):
            batch = dry_run_bulk_import(
                actor=self.admin,
                school=self.school,
                kind=BulkImportBatch.Kind.TEACHERS,
                content=content,
                mode=BulkImportBatch.Mode.SKIP,
            )
            self.assertEqual(batch.preview[0]["action"], "skip")
            commit_bulk_import(actor=self.admin, school=self.school, batch=batch)
            user = User.objects.get(school=self.school, username="Tskip")
            self.assertEqual(user.full_name, "Original")

    def test_parent_unknown_student_error(self):
        content = _csv(
            ["full_name", "username", "email", "phone", "admission_numbers"],
            [
                {
                    "full_name": "Parent",
                    "username": "Pone",
                    "email": "",
                    "phone": "",
                    "admission_numbers": "MISSING",
                }
            ],
        )
        with tenant_context(self.school):
            batch = dry_run_bulk_import(
                actor=self.admin,
                school=self.school,
                kind=BulkImportBatch.Kind.PARENTS,
                content=content,
            )
            self.assertGreaterEqual(batch.error_count, 1)
            self.assertTrue(any("admission" in e.lower() for e in batch.preview[0]["errors"]))

    def test_students_and_links_import(self):
        content = _csv(
            [
                "full_name",
                "admission_number",
                "roll_number",
                "grade",
                "section",
                "guardian_name",
                "guardian_phone",
            ],
            [
                {
                    "full_name": "Kabir",
                    "admission_number": "SS-9",
                    "roll_number": "9",
                    "grade": "6",
                    "section": "A",
                    "guardian_name": "",
                    "guardian_phone": "",
                }
            ],
        )
        with tenant_context(self.school):
            batch = dry_run_bulk_import(
                actor=self.admin,
                school=self.school,
                kind=BulkImportBatch.Kind.STUDENTS,
                content=content,
            )
            commit_bulk_import(actor=self.admin, school=self.school, batch=batch)
            self.assertTrue(Student.objects.filter(admission_number="SS-9").exists())
            parent = create_login_user(
                actor=self.admin,
                school=self.school,
                role=User.Role.PARENT,
                full_name="Guardian",
                username="Pguard",
            )["user"]
            link_csv = _csv(
                ["parent_username", "admission_number"],
                [{"parent_username": "Pguard", "admission_number": "SS-9"}],
            )
            link_batch = dry_run_bulk_import(
                actor=self.admin,
                school=self.school,
                kind=BulkImportBatch.Kind.LINKS,
                content=link_csv,
            )
            commit_bulk_import(actor=self.admin, school=self.school, batch=link_batch)
            self.assertTrue(
                ParentLink.objects.filter(parent=parent, student__admission_number="SS-9").exists()
            )

    def test_other_school_cannot_see_batch(self):
        content = _csv(
            ["full_name", "username", "employee_code", "email", "phone", "subject_codes", "section_labels"],
            [
                {
                    "full_name": "X",
                    "username": "Tx",
                    "employee_code": "T-X",
                    "email": "",
                    "phone": "",
                    "subject_codes": "",
                    "section_labels": "",
                }
            ],
        )
        with tenant_context(self.school):
            batch = dry_run_bulk_import(
                actor=self.admin,
                school=self.school,
                kind=BulkImportBatch.Kind.TEACHERS,
                content=content,
            )
        other = open_school(name="Lake", slug="lake")
        other_admin = make_user(other, "Other Admin", "oa@x.test", User.Role.ADMIN)
        self.client.force_login(other_admin)
        self.client.defaults["HTTP_HOST"] = "lake.localhost"
        response = self.client.get(reverse("bulk_preview", args=[batch.pk]))
        self.assertEqual(response.status_code, 404)
