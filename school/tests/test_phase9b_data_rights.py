"""Phase 9b: school export, deletion holds/purge, support consent API."""

from __future__ import annotations

import zipfile
from datetime import timedelta
from pathlib import Path

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from karobapaar.platform.models import PlatformAuditEvent
from karobapaar.platform.services import create_api_token
from school.data_rights import (
    DataRightsError,
    get_export_for_download,
    purge_child_personal_data,
    purge_school_personal_data,
    request_school_export,
    start_child_deletion_hold,
    start_school_deletion_hold,
    signoff_school_deletion,
)
from school.models import (
    ChildDeletionHold,
    ParentLink,
    SchoolAuditEvent,
    SchoolDeletionHold,
    Student,
    User,
)
from school.privacy import (
    consent_status_for_section,
    copy_draft_to_school,
    ensure_platform_draft,
    publish_notice,
    record_consent_batch,
)
from school.models import ConsentPurpose
from school.tenancy import tenant_context
from school.tests.test_phase1 import make_section, make_student, make_user
from school.tests.test_phase2b import PhaseCase, confirm_otp, platform_user
from django.test import Client


class DataExportTests(PhaseCase):
    def setUp(self):
        super().setUp()
        self.tech, self.device = platform_user("tech9b", User.Role.PLATFORM_SUPERUSER)
        self.section = make_section(self.school, "6", "A")
        self.student = make_student(self.school, self.section, "Aisha", "EXP-1")
        with tenant_context(self.other):
            other_section = make_section(self.other, "6", "A")
            make_student(self.other, other_section, "Other Kid", "EXP-OTHER")

    def test_non_staff_refused(self):
        from django.core.exceptions import PermissionDenied

        with self.assertRaises(PermissionDenied):
            request_school_export(
                actor=self.admin, school=self.school, request_reference="REQ-1001"
            )

    @override_settings(KAROBAPAAR_EXPORT_ROOT="/tmp/karobapaar-exports-test")
    def test_export_school_scoped_audited_no_secrets(self):
        Path("/tmp/karobapaar-exports-test").mkdir(parents=True, exist_ok=True)
        before = PlatformAuditEvent.objects.count()
        job = request_school_export(
            actor=self.tech, school=self.school, request_reference="REQ-1001"
        )
        self.assertEqual(job.school_id, self.school.pk)
        self.assertTrue(SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.DATA_EXPORT).exists())
        self.assertEqual(PlatformAuditEvent.objects.count(), before + 1)
        with zipfile.ZipFile(job.file_path) as zf:
            names = set(zf.namelist())
            self.assertIn("students.csv", names)
            self.assertIn("parents.csv", names)
            self.assertIn("consent.csv", names)
            self.assertIn("marks.csv", names)
            students = zf.read("students.csv").decode()
            self.assertIn("Aisha", students)
            self.assertNotIn("Other Kid", students)
            self.assertNotIn("password", students.lower())
            for name in names:
                blob = zf.read(name).decode(errors="ignore").lower()
                self.assertNotIn("password_hash", blob)
                self.assertNotIn("pbkdf2", blob)
                self.assertNotIn("argon2", blob)

    @override_settings(KAROBAPAAR_EXPORT_ROOT="/tmp/karobapaar-exports-test")
    def test_one_time_download_then_expired(self):
        Path("/tmp/karobapaar-exports-test").mkdir(parents=True, exist_ok=True)
        job = request_school_export(
            actor=self.tech, school=self.school, request_reference="REQ-1002"
        )
        got = get_export_for_download(actor=self.tech, token=job.token)
        self.assertEqual(got.pk, job.pk)
        with self.assertRaises(DataRightsError):
            get_export_for_download(actor=self.tech, token=job.token)


class ChildDeletionTests(PhaseCase):
    def setUp(self):
        super().setUp()
        self.tech, _ = platform_user("techdel", User.Role.PLATFORM_SUPERUSER)
        self.section = make_section(self.school, "6", "A")
        self.student = make_student(self.school, self.section, "Aisha Rahman", "DEL-1")

    def test_hold_enforced_and_dispute_blocks_purge(self):
        hold = start_child_deletion_hold(
            actor=self.tech,
            school=self.school,
            student=self.student,
            request_reference="DEL-REQ-1",
        )
        self.student.refresh_from_db()
        self.assertIsNotNone(self.student.archived_at)
        with self.assertRaises(DataRightsError):
            purge_child_personal_data(actor=self.tech, hold=hold)
        hold.hold_until = timezone.now() - timedelta(hours=1)
        hold.save(update_fields=["hold_until"])
        self.student.dispute_open = True
        self.student.save(update_fields=["dispute_open"])
        hold.dispute_open = True
        hold.save(update_fields=["dispute_open"])
        with self.assertRaises(DataRightsError):
            purge_child_personal_data(actor=self.tech, hold=hold)
        self.student.dispute_open = False
        self.student.save(update_fields=["dispute_open"])
        hold.dispute_open = False
        hold.save(update_fields=["dispute_open"])
        purge_child_personal_data(actor=self.tech, hold=hold)
        self.student.refresh_from_db()
        self.assertTrue(self.student.full_name.startswith("Removed student"))
        self.assertEqual(self.student.guardian_name, "")
        self.assertEqual(self.student.guardian_phone, "")
        self.assertIsNotNone(self.student.personal_data_purged_at)
        self.assertTrue(
            SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.CHILD_DELETE_PURGE).exists()
        )

    def test_school_purge_needs_signoff_and_hold(self):
        hold = start_school_deletion_hold(
            actor=self.tech,
            school=self.school,
            request_reference="SCH-DEL-1",
            checklist={"backups_noted": True, "admin_confirmed": True},
        )
        with self.assertRaises(DataRightsError):
            purge_school_personal_data(actor=self.tech, hold=hold)
        signoff_school_deletion(
            actor=self.tech,
            hold=hold,
            checklist={"backups_noted": True, "admin_confirmed": True, "retention_days": 365},
        )
        with self.assertRaises(DataRightsError):
            purge_school_personal_data(actor=self.tech, hold=hold)
        hold.hold_until = timezone.now() - timedelta(hours=1)
        hold.save(update_fields=["hold_until"])
        purge_school_personal_data(actor=self.tech, hold=hold)
        self.student.refresh_from_db()
        self.assertTrue(self.student.full_name.startswith("Removed student"))
        hold.refresh_from_db()
        self.assertEqual(hold.status, SchoolDeletionHold.Status.PURGED)


class SupportConsentApiTests(PhaseCase):
    def setUp(self):
        super().setUp()
        self.support, self.device = platform_user("sup9b", User.Role.PLATFORM_SUPPORT)
        panel = Client(HTTP_HOST="admin.localhost")
        panel.force_login(self.support)
        confirm_otp(panel, self.device)
        self.support.is_verified = lambda: True
        _token, self.raw = create_api_token(actor=self.support, name="Consent support")
        self.api = APIClient(HTTP_HOST="admin.localhost")
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {self.raw}")
        self.section = make_section(self.school, "6", "A")
        self.student = make_student(self.school, self.section, "Aisha", "SUP-C")
        self.parent = make_user(
            self.school, "Meera", "meera-sup@sunrise.test", User.Role.PARENT, "Psup"
        )
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.student)
        ensure_platform_draft()
        with tenant_context(self.school):
            notice = copy_draft_to_school(school=self.school, actor=self.admin)
            publish_notice(school=self.school, notice=notice, actor=self.admin)

    def test_consent_status_counts_only_and_audited(self):
        before = PlatformAuditEvent.objects.count()
        response = self.api.get(
            "/api/support/v1/consent/",
            {"school": "sunrise"},
            HTTP_X_REQUEST_ID="consent-1",
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["school"], "sunrise")
        self.assertIsNotNone(body["notice"])
        blob = str(body)
        self.assertNotIn("Aisha", blob)
        self.assertNotIn("Meera", blob)
        self.assertNotIn("@", blob)
        self.assertIn("missing_count", blob)
        self.assertEqual(PlatformAuditEvent.objects.count(), before + 1)
        event = PlatformAuditEvent.objects.order_by("-pk").first()
        self.assertEqual(event.action, "support.consent_status")

    def test_school_staff_refused(self):
        school_api = APIClient(HTTP_HOST="admin.localhost")
        school_api.force_authenticate(user=self.admin)
        response = school_api.get("/api/support/v1/consent/", {"school": "sunrise"})
        self.assertIn(response.status_code, (401, 403))

    def test_tenant_isolation_on_status_helper(self):
        status = consent_status_for_section(self.school, self.section)
        self.assertEqual(status["total_students"], 1)
        self.assertEqual(status["accepted"], 0)
        from school.privacy import current_published_notice

        with tenant_context(self.school):
            notice = current_published_notice(self.school)
            record_consent_batch(
                school=self.school,
                parent=self.parent,
                notice=notice,
                decisions={ConsentPurpose.CORE_SCHOOL_SERVICE: True},
                source_ip="127.0.0.1",
            )
        status2 = consent_status_for_section(self.school, self.section)
        self.assertEqual(status2["accepted"], 1)
