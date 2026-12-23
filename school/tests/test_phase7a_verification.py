"""Phase 7a verification proofs (a–n). No production behaviour change beyond inactive-session guard."""

import io
import logging
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from school.models import (
    AttendanceMark,
    BulkImportBatch,
    CredentialsSheet,
    MarkEntry,
    ParentLink,
    School,
    SchoolAuditEvent,
    SecurityEvent,
    Student,
    StudentSectionHistory,
    Subject,
    Teacher,
    User,
)
from school.people_services import (
    CREDENTIALS_TTL,
    MAX_CSV_BYTES,
    MAX_CSV_ROWS,
    UPLOAD_RATE_LIMIT,
    PeopleError,
    commit_bulk_import,
    create_login_user,
    download_credentials_sheet,
    dry_run_bulk_import,
    move_student,
    neutralize_csv_cell,
    reset_school_user_password,
    set_school_user_active,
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
from school.tests.test_phase7a_users import _csv
from workflow.models import AuditEvent, WorkItem
from workflow.services import create_item, edit_attendance_marks, submit


class Phase7aVerificationADryRun(OfficeCase):
    """(a) Dry run creates zero users, zero audit rows, zero credential records."""

    def test_a_dry_run_creates_zero_users_audits_and_credentials(self):
        Subject.objects.create(school=self.school, name="Maths", code="MATH")
        make_section(self.school, "6", "A")
        content = _csv(
            ["full_name", "username", "employee_code", "email", "phone", "subject_codes", "section_labels"],
            [
                {
                    "full_name": "Dry Teacher",
                    "username": "Tdry",
                    "employee_code": "T-DRY",
                    "email": "",
                    "phone": "",
                    "subject_codes": "MATH",
                    "section_labels": "6-A",
                }
            ],
        )
        users_before = User.objects.filter(school=self.school).count()
        audit_before = SchoolAuditEvent.objects.filter(school=self.school).count()
        cred_before = CredentialsSheet.objects.filter(school=self.school).count()
        security_before = SecurityEvent.unscoped.filter(school=self.school).count()
        batch = dry_run_bulk_import(
            actor=self.admin,
            school=self.school,
            kind=BulkImportBatch.Kind.TEACHERS,
            content=content,
        )
        self.assertEqual(batch.error_count, 0)
        self.assertEqual(User.objects.filter(school=self.school).count(), users_before)
        self.assertEqual(SchoolAuditEvent.objects.filter(school=self.school).count(), audit_before)
        self.assertEqual(CredentialsSheet.objects.filter(school=self.school).count(), cred_before)
        self.assertEqual(SecurityEvent.unscoped.filter(school=self.school).count(), security_before)
        self.assertFalse(User.objects.filter(school=self.school, username="Tdry").exists())


class Phase7aVerificationBBadRow(OfficeCase):
    """(b) One bad row blocks the whole file; DB counts unchanged."""

    def test_b_bad_row_blocks_file_database_unchanged(self):
        content = _csv(
            ["full_name", "username", "employee_code", "email", "phone", "subject_codes", "section_labels"],
            [
                {
                    "full_name": "Good",
                    "username": "Tgoodb",
                    "employee_code": "T-GB",
                    "email": "",
                    "phone": "",
                    "subject_codes": "",
                    "section_labels": "",
                },
                {
                    "full_name": "Bad",
                    "username": "Tbadb",
                    "employee_code": "T-BB",
                    "email": "",
                    "phone": "99",
                    "subject_codes": "",
                    "section_labels": "",
                },
            ],
        )
        users_before = User.objects.filter(school=self.school).count()
        teachers_before = Teacher.objects.filter(school=self.school).count()
        batch = dry_run_bulk_import(
            actor=self.admin,
            school=self.school,
            kind=BulkImportBatch.Kind.TEACHERS,
            content=content,
        )
        self.assertGreaterEqual(batch.error_count, 1)
        with self.assertRaises(PeopleError):
            commit_bulk_import(actor=self.admin, school=self.school, batch=batch)
        self.assertEqual(User.objects.filter(school=self.school).count(), users_before)
        self.assertEqual(Teacher.objects.filter(school=self.school).count(), teachers_before)
        self.assertFalse(User.objects.filter(username="Tgoodb").exists())


class Phase7aVerificationCPasswordLeak(OfficeCase):
    """(c) Temporary password never in logs, audits, DB plaintext, or URLs."""

    def _assert_absent(self, password, blobs):
        for blob in blobs:
            self.assertNotIn(password, blob)

    def test_c_password_absent_from_logs_audits_db_and_urls(self):
        logger = logging.getLogger("django")
        captured = []

        def capture(msg, *args, **kwargs):
            captured.append(str(msg) % args if args else str(msg))

        with mock.patch.object(logger, "info", side_effect=capture), mock.patch.object(
            logger, "warning", side_effect=capture
        ), mock.patch.object(logger, "error", side_effect=capture):
            created = create_login_user(
                actor=self.admin,
                school=self.school,
                role=User.Role.TEACHER,
                full_name="Leak Check",
                username="Tleak",
                employee_code="T-LK",
            )
            password = created["password"]
            reset_pw = reset_school_user_password(
                actor=self.admin, school=self.school, user=created["user"]
            )
            content = _csv(
                [
                    "full_name",
                    "username",
                    "employee_code",
                    "email",
                    "phone",
                    "subject_codes",
                    "section_labels",
                ],
                [
                    {
                        "full_name": "Bulk Leak",
                        "username": "Tbleak",
                        "employee_code": "T-BL",
                        "email": "",
                        "phone": "",
                        "subject_codes": "",
                        "section_labels": "",
                    }
                ],
            )
            batch = dry_run_bulk_import(
                actor=self.admin,
                school=self.school,
                kind=BulkImportBatch.Kind.TEACHERS,
                content=content,
            )
            result = commit_bulk_import(actor=self.admin, school=self.school, batch=batch)
            bulk_pw = None
            if result["sheet"]:
                body = download_credentials_sheet(
                    actor=self.admin, school=self.school, token=result["sheet"].token
                )
                # Sheet may contain password by design; strip for leak checks elsewhere.
                for line in body.splitlines()[1:]:
                    parts = line.split(",")
                    if parts and parts[1].strip("'") == "Tbleak":
                        bulk_pw = parts[-1].strip("'")

        passwords = [password, reset_pw] + ([bulk_pw] if bulk_pw else [])
        for pw in passwords:
            self.assertTrue(pw)
            self._assert_absent(pw, captured)
            for event in SchoolAuditEvent.objects.filter(school=self.school):
                self._assert_absent(
                    pw, [str(event.note), str(event.old_value), str(event.new_value)]
                )
            for event in SecurityEvent.unscoped.filter(school=self.school):
                self._assert_absent(pw, [event.note, event.username, event.action])
            for event in AuditEvent.unscoped.filter(school=self.school):
                self._assert_absent(
                    pw,
                    [event.note, str(event.old_value), str(event.new_value), event.action],
                )
            # Not stored in plain text on the user row.
            user = User.objects.get(school=self.school, username="Tleak")
            self.assertNotEqual(user.password, pw)
            self.assertNotIn(pw, user.password)
            self.assertTrue(user.password.startswith("argon2") or user.password.startswith("pbkdf2"))

        # Create view must not put the password in the URL.
        response = self.client.post(
            reverse("user_create"),
            {
                "role": User.Role.COORDINATOR,
                "full_name": "Url Check",
                "username": "Curlc",
                "email": "",
                "phone": "",
                "employee_code": "",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("password=", response.request.get("QUERY_STRING", "") or "")
        # Password appears in body once (reveal page) — that is intentional; not in Location.
        self.assertFalse(response.has_header("Location") and "password" in response["Location"].lower())


class Phase7aVerificationDCredentials(OfficeCase):
    """(d) Credentials sheet: once, second fails, expires, other admins fail."""

    def _sheet(self, tag):
        cache.clear()
        content = _csv(
            ["full_name", "username", "employee_code", "email", "phone", "subject_codes", "section_labels"],
            [
                {
                    "full_name": f"Cred {tag}",
                    "username": f"Tcred{tag}",
                    "employee_code": f"T-C{tag}",
                    "email": "",
                    "phone": "",
                    "subject_codes": "",
                    "section_labels": "",
                }
            ],
        )
        batch = dry_run_bulk_import(
            actor=self.admin,
            school=self.school,
            kind=BulkImportBatch.Kind.TEACHERS,
            content=content,
        )
        self.assertEqual(batch.error_count, 0, batch.preview)
        sheet = commit_bulk_import(actor=self.admin, school=self.school, batch=batch)["sheet"]
        self.assertIsNotNone(sheet)
        return sheet

    def test_d_credentials_once_expire_and_other_admins_fail(self):
        sheet = self._sheet("1")
        first = download_credentials_sheet(
            actor=self.admin, school=self.school, token=sheet.token
        )
        self.assertIn("Tcred1", first)
        with self.assertRaises(PeopleError):
            download_credentials_sheet(
                actor=self.admin, school=self.school, token=sheet.token
            )

        # Fresh sheet for expiry.
        sheet2 = self._sheet("2")
        CredentialsSheet.objects.filter(pk=sheet2.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        with self.assertRaises(PeopleError):
            download_credentials_sheet(
                actor=self.admin, school=self.school, token=sheet2.token
            )

        # Another admin same school cannot download.
        sheet3 = self._sheet("3")
        other_admin = make_user(
            self.school, "Second Admin", "second@x.test", User.Role.ADMIN, "Asecond"
        )
        with self.assertRaises(Exception):
            download_credentials_sheet(
                actor=other_admin, school=self.school, token=sheet3.token
            )

        # Admin of another school cannot download.
        other_school = open_school(name="Other", slug="otherschool")
        foreign = make_user(other_school, "Foreign", "f@o.test", User.Role.ADMIN, "Afor")
        with self.assertRaises(Exception):
            download_credentials_sheet(
                actor=foreign, school=other_school, token=sheet3.token
            )
        with self.assertRaises(Exception):
            download_credentials_sheet(
                actor=foreign, school=self.school, token=sheet3.token
            )


class Phase7aVerificationEForcedChange(OfficeCase):
    """(e) First login forces password change; nothing else reachable."""

    def test_e_forced_change_blocks_all_other_paths(self):
        result = create_login_user(
            actor=self.admin,
            school=self.school,
            role=User.Role.TEACHER,
            full_name="Force",
            username="Tforce",
            employee_code="T-FO",
        )
        client = Client(HTTP_HOST="sample.localhost")
        client.post(
            reverse("login"),
            {"username": "Tforce", "password": result["password"]},
        )
        for name, args in [
            ("home", []),
            ("teachers", []),
            ("students", []),
            ("my_classes", []),
            ("settings", []),
            ("attendance", []),
        ]:
            response = client.get(reverse(name, args=args))
            self.assertEqual(
                response.status_code,
                302,
                msg=f"{name} should redirect to password change",
            )
            self.assertEqual(response.url, reverse("password_change"))
        # Password change itself is reachable.
        self.assertEqual(client.get(reverse("password_change")).status_code, 200)


class Phase7aVerificationFDeactivate(OfficeCase):
    """(f) Deactivated cannot log in or use session; reactivate restores. No school API tokens."""

    def test_f_deactivate_kills_login_and_session_reactivate_restores(self):
        teacher = make_teacher(self.school, "Active One", "ao@x.test", "T-AO")
        client = Client(HTTP_HOST="sample.localhost")
        client.force_login(teacher.user)
        self.assertEqual(client.get(reverse("home")).status_code, 200)

        set_school_user_active(
            actor=self.admin, school=self.school, user=teacher.user, active=False
        )
        # Existing session must be rejected (sent to sign-in; next= may be present).
        response = client.get(reverse("home"))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.url.startswith(reverse("login")),
            msg=f"expected login redirect, got {response.url!r}",
        )

        # Fresh login refused.
        client2 = Client(HTTP_HOST="sample.localhost")
        failed = client2.post(
            reverse("login"),
            {"username": teacher.user.username, "password": PASSWORD},
        )
        self.assertContains(failed, "That username or password is not right. Try again.")

        # School users have no platform ApiToken; nothing to revoke there.
        from karobapaar.platform.models import ApiToken

        self.assertFalse(ApiToken.objects.filter(user=teacher.user).exists())

        set_school_user_active(
            actor=self.admin, school=self.school, user=teacher.user, active=True
        )
        ok = Client(HTTP_HOST="sample.localhost")
        ok.force_login(teacher.user)
        self.assertEqual(ok.get(reverse("home")).status_code, 200)


class Phase7aVerificationGUsername(OfficeCase):
    """(g) Unique per school; same username allowed in two schools."""

    def test_g_username_unique_per_school_and_shared_across_schools(self):
        create_login_user(
            actor=self.admin,
            school=self.school,
            role=User.Role.TEACHER,
            full_name="One",
            username="Tshared",
            employee_code="T-S1",
        )
        with self.assertRaises(PeopleError):
            create_login_user(
                actor=self.admin,
                school=self.school,
                role=User.Role.TEACHER,
                full_name="Two",
                username="Tshared",
                employee_code="T-S2",
            )
        other = open_school(name="Twin", slug="twin")
        with tenant_context(other):
            other_admin = make_user(other, "Twin Admin", "ta@t.test", User.Role.ADMIN)
            create_login_user(
                actor=other_admin,
                school=other,
                role=User.Role.TEACHER,
                full_name="Twin Teacher",
                username="Tshared",
                employee_code="T-S1",
            )
        self.assertEqual(User.objects.filter(username="Tshared").count(), 2)
        self.assertEqual(
            set(User.objects.filter(username="Tshared").values_list("login_id", flat=True)),
            {"sample:Tshared", "twin:Tshared"},
        )


class Phase7aVerificationHCrossTenant(OfficeCase):
    """(h) Admin A cannot touch school B users by URL id."""

    def test_h_admin_cannot_access_other_school_user_by_url_id(self):
        other = open_school(name="Lake", slug="lake")
        with tenant_context(other):
            foreign = make_teacher(other, "Foreign", "f@l.test", "T-F")
        # Logged in as sample admin, try lake teacher ids.
        for name in ("school_user_reset", "school_user_deactivate", "school_user_reactivate"):
            response = self.client.post(reverse(name, args=[foreign.user.pk]))
            self.assertEqual(response.status_code, 404, msg=name)
        response = self.client.get(reverse("teacher_edit", args=[foreign.pk]))
        self.assertEqual(response.status_code, 404)
        response = self.client.post(reverse("teacher_archive", args=[foreign.pk]))
        self.assertEqual(response.status_code, 404)


class Phase7aVerificationIRoleGate(OfficeCase):
    """(i) Teacher and parent cannot reach people-admin screens."""

    def test_i_teacher_and_parent_blocked_from_people_screens(self):
        teacher = make_teacher(self.school, "T Gate", "tg@x.test", "T-G")
        parent = make_user(self.school, "P Gate", "pg@x.test", User.Role.PARENT, "Pgate")
        urls = [
            reverse("school_users"),
            reverse("user_create"),
            reverse("bulk_import"),
            reverse("bulk_upload", args=["teachers"]),
            reverse("bulk_template", args=["teachers"]),
        ]
        for role_user in (teacher.user, parent):
            self.client.force_login(role_user)
            for url in urls:
                response = self.client.get(url)
                self.assertIn(
                    response.status_code,
                    (403, 302),
                    msg=f"{role_user.role} GET {url} → {response.status_code}",
                )


class Phase7aVerificationJInjection(OfficeCase):
    """(j) CSV injection neutralized in credentials sheet."""

    def test_j_credentials_sheet_neutralizes_formula_cells(self):
        for bad in ("=1+1", "+cmd", "-1", "@sum"):
            self.assertTrue(neutralize_csv_cell(bad).startswith("'"))
        content = _csv(
            ["full_name", "username", "employee_code", "email", "phone", "subject_codes", "section_labels"],
            [
                {
                    "full_name": "=Hack",
                    "username": "Thack",
                    "employee_code": "T-H",
                    "email": "",
                    "phone": "",
                    "subject_codes": "",
                    "section_labels": "",
                }
            ],
        )
        batch = dry_run_bulk_import(
            actor=self.admin,
            school=self.school,
            kind=BulkImportBatch.Kind.TEACHERS,
            content=content,
        )
        sheet = commit_bulk_import(actor=self.admin, school=self.school, batch=batch)["sheet"]
        body = download_credentials_sheet(
            actor=self.admin, school=self.school, token=sheet.token
        )
        self.assertIn("'=Hack", body)
        # Raw formula must not appear as a leading cell value.
        for line in body.splitlines()[1:]:
            for cell in line.split(","):
                if cell and cell[0] in "=+-@":
                    self.fail(f"Unneutralized cell: {cell!r}")


class Phase7aVerificationKLimits(OfficeCase):
    """(k) Row, size, and rate limits enforced."""

    def setUp(self):
        super().setUp()
        cache.clear()

    def test_k_row_file_and_rate_limits(self):
        headers = [
            "full_name",
            "username",
            "employee_code",
            "email",
            "phone",
            "subject_codes",
            "section_labels",
        ]
        # File size (rate counter cleared so this probe does not burn the quota).
        cache.clear()
        huge = b"x" * (MAX_CSV_BYTES + 10)
        with self.assertRaises(PeopleError):
            dry_run_bulk_import(
                actor=self.admin,
                school=self.school,
                kind=BulkImportBatch.Kind.TEACHERS,
                content=huge,
            )
        # Row count.
        cache.clear()
        rows = [
            {
                "full_name": f"Person {i}",
                "username": f"Trow{i}",
                "employee_code": f"T-R{i}",
                "email": "",
                "phone": "",
                "subject_codes": "",
                "section_labels": "",
            }
            for i in range(MAX_CSV_ROWS + 1)
        ]
        with self.assertRaises(PeopleError):
            dry_run_bulk_import(
                actor=self.admin,
                school=self.school,
                kind=BulkImportBatch.Kind.TEACHERS,
                content=_csv(headers, rows),
            )
        # Rate limit.
        cache.clear()
        tiny = _csv(
            headers,
            [
                {
                    "full_name": "Rate",
                    "username": "Trate",
                    "employee_code": "T-RT",
                    "email": "",
                    "phone": "",
                    "subject_codes": "",
                    "section_labels": "",
                }
            ],
        )
        for _ in range(UPLOAD_RATE_LIMIT):
            dry_run_bulk_import(
                actor=self.admin,
                school=self.school,
                kind=BulkImportBatch.Kind.TEACHERS,
                content=tiny,
            )
        with self.assertRaises(PeopleError):
            dry_run_bulk_import(
                actor=self.admin,
                school=self.school,
                kind=BulkImportBatch.Kind.TEACHERS,
                content=tiny,
            )


class Phase7aVerificationLSubscription(OfficeCase):
    """(l) Read-only and blocked schools cannot create users."""

    def test_l_read_only_and_blocked_refuse_create(self):
        self.school.paid_until = timezone.localdate() - timedelta(days=1)
        self.school.grace_days = 14
        self.school.save(update_fields=["paid_until", "grace_days"])
        self.assertEqual(self.school.access_state(), School.Access.READ_ONLY)
        response = self.client.post(
            reverse("user_create"),
            {
                "role": User.Role.TEACHER,
                "full_name": "No",
                "username": "Tno",
                "employee_code": "T-NO",
            },
        )
        self.assertEqual(response.status_code, 403)

        self.school.status = School.Status.SUSPENDED
        self.school.save(update_fields=["status"])
        self.assertEqual(self.school.access_state(), School.Access.BLOCKED)
        response = self.client.post(
            reverse("user_create"),
            {
                "role": User.Role.TEACHER,
                "full_name": "No2",
                "username": "Tno2",
                "employee_code": "T-NO2",
            },
        )
        self.assertEqual(response.status_code, 403)


class Phase7aVerificationMMove(OfficeCase):
    """(m) Move keeps history and does not lose attendance or marks."""

    def test_m_move_keeps_history_attendance_and_marks(self):
        section_a = make_section(self.school, "6", "A")
        section_b = make_section(self.school, "6", "B")
        student = make_student(self.school, section_a, "Aisha", "SS-M1", "1")
        teacher = make_teacher(self.school, "Mark T", "mt@x.test", "T-MT")
        day = timezone.localdate()
        attendance_item = create_item(
            actor=teacher.user,
            owner=teacher.user,
            school=self.school,
            kind=WorkItem.Kind.ATTENDANCE,
            title="Register",
            section=section_a,
            day=day,
        )
        AttendanceMark.objects.create(
            school=self.school,
            work_item=attendance_item,
            student=student,
            status=AttendanceMark.Status.PRESENT,
        )
        marks_item = create_item(
            actor=teacher.user,
            owner=teacher.user,
            school=self.school,
            kind=WorkItem.Kind.MARKS,
            title="Unit test",
            section=section_a,
        )
        MarkEntry.objects.create(
            school=self.school,
            work_item=marks_item,
            student=student,
            status=MarkEntry.Status.SCORED,
            marks="88",
        )
        att_pk = AttendanceMark.objects.get(student=student).pk
        mark_pk = MarkEntry.objects.get(student=student).pk
        move_student(
            actor=self.admin,
            school=self.school,
            student=student,
            to_section=section_b,
            roll_number="2",
        )
        student.refresh_from_db()
        self.assertEqual(student.section_id, section_b.pk)
        history = StudentSectionHistory.objects.get(student=student)
        self.assertEqual(history.from_section_id, section_a.pk)
        self.assertEqual(history.to_section_id, section_b.pk)
        self.assertTrue(AttendanceMark.objects.filter(pk=att_pk, student=student).exists())
        self.assertEqual(AttendanceMark.objects.get(pk=att_pk).status, AttendanceMark.Status.PRESENT)
        self.assertTrue(MarkEntry.objects.filter(pk=mark_pk, student=student).exists())
        self.assertEqual(str(MarkEntry.objects.get(pk=mark_pk).marks), "88.00")


class Phase7aVerificationNReupload(OfficeCase):
    """(n) Re-upload does not duplicate; update only when mode=update."""

    def test_n_reupload_skip_and_update_modes(self):
        cache.clear()  # the hourly upload limit is shared with other tests
        create_login_user(
            actor=self.admin,
            school=self.school,
            role=User.Role.TEACHER,
            full_name="Original Name",
            username="Treup",
            employee_code="T-RE",
            email="old@x.test",
        )
        headers = [
            "full_name",
            "username",
            "employee_code",
            "email",
            "phone",
            "subject_codes",
            "section_labels",
        ]
        row = {
            "full_name": "Updated Name",
            "username": "Treup",
            "employee_code": "T-RE",
            "email": "new@x.test",
            "phone": "9000000111",
            "subject_codes": "",
            "section_labels": "",
        }
        content = _csv(headers, [row])
        before = User.objects.filter(school=self.school, username="Treup").count()
        batch_skip = dry_run_bulk_import(
            actor=self.admin,
            school=self.school,
            kind=BulkImportBatch.Kind.TEACHERS,
            content=content,
            mode=BulkImportBatch.Mode.SKIP,
        )
        self.assertEqual(batch_skip.preview[0]["action"], "skip")
        commit_bulk_import(actor=self.admin, school=self.school, batch=batch_skip)
        self.assertEqual(User.objects.filter(school=self.school, username="Treup").count(), before)
        user = User.objects.get(school=self.school, username="Treup")
        self.assertEqual(user.full_name, "Original Name")
        self.assertEqual(user.email, "old@x.test")

        cache.clear()
        batch_update = dry_run_bulk_import(
            actor=self.admin,
            school=self.school,
            kind=BulkImportBatch.Kind.TEACHERS,
            content=content,
            mode=BulkImportBatch.Mode.UPDATE,
        )
        self.assertEqual(batch_update.preview[0]["action"], "update")
        commit_bulk_import(actor=self.admin, school=self.school, batch=batch_update)
        self.assertEqual(User.objects.filter(school=self.school, username="Treup").count(), 1)
        user.refresh_from_db()
        self.assertEqual(user.full_name, "Updated Name")
        self.assertEqual(user.email, "new@x.test")
        teacher = user.teacher_profile
        teacher.refresh_from_db()
        self.assertEqual(teacher.phone, "9000000111")
