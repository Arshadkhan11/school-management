"""Phase 9b verification: consent gate, append-only, export/purge, brand, support API."""

from __future__ import annotations

import zipfile
from datetime import timedelta
from pathlib import Path

from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice
from rest_framework.test import APIClient

from karobapaar.platform.models import PlatformAuditEvent
from karobapaar.platform.services import create_api_token
from school.data_rights import (
    DataRightsError,
    get_export_for_download,
    purge_child_personal_data,
    purge_school_personal_data,
    request_school_export,
    scan_personal_text_hits,
    signoff_school_deletion,
    start_child_deletion_hold,
    start_school_deletion_hold,
)
from school.models import (
    AttendanceMark,
    ConsentPurpose,
    ConsentRecord,
    LeaveRequest,
    MarkEntry,
    Notification,
    NotificationDelivery,
    ParentLink,
    PrivacyNotice,
    SchoolAuditEvent,
    SchoolDeletionHold,
    Student,
    User,
)
from school.notify import enqueue_notification
from school.notify_worker import process_one
from school.privacy import (
    ai_features_allowed_for_child,
    copy_draft_to_school,
    ensure_platform_draft,
    parent_allows_purpose,
    parent_needs_consent,
    publish_notice,
    record_consent_batch,
)
from school.tenancy import tenant_context
from school.tests.test_phase1 import PASSWORD, make_section, make_student, make_user
from school.tests.test_phase2b import PhaseCase, confirm_otp, platform_user
from workflow.models import WorkItem
from workflow.services import create_item


def _publish(school, actor):
    ensure_platform_draft()
    with tenant_context(school):
        notice = copy_draft_to_school(school=school, actor=actor)
        return publish_notice(school=school, notice=notice, actor=actor)


class ConsentGateHardeningTests(PhaseCase):
    """(a)(b) Parent without current consent cannot reach child data."""

    def setUp(self):
        super().setUp()
        self.section = make_section(self.school, "6", "A")
        self.child = make_student(self.school, self.section, "Aisha Gate", "GATE-1")
        self.parent = make_user(
            self.school, "Meera Gate", "meera-gate@sunrise.test", User.Role.PARENT, "Pgate"
        )
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.child)
        self.notice = _publish(self.school, self.admin)
        self.client = Client(HTTP_HOST="sunrise.localhost")
        self.client.force_login(self.parent)

    def _assert_gated(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 302, msg=path)
        self.assertEqual(response.url, reverse("consent_gate"), msg=path)

    def test_a_ungated_parent_blocked_from_child_surfaces(self):
        self.assertTrue(parent_needs_consent(self.parent))
        # Consent page reachable while gated.
        self.assertEqual(self.client.get(reverse("consent_gate")).status_code, 200)

        work = create_item(
            school=self.school,
            kind=WorkItem.Kind.ATTENDANCE,
            title="Day",
            section=self.section,
            actor=self.admin,
            owner=self.admin,
        )
        leave = LeaveRequest.objects.create(
            school=self.school,
            kind=LeaveRequest.Kind.STUDENT,
            status=LeaveRequest.Status.APPROVED,
            student=self.child,
            from_date=timezone.localdate(),
            to_date=timezone.localdate(),
            reason="Trip",
            submitted_by=self.parent,
        )
        note = Notification.objects.create(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.ABSENCE_MARKED,
            title="Absent",
            body="Body",
            idempotency_key="gate-note-1",
            source_type="student",
            source_id=self.child.pk,
        )

        blocked = [
            reverse("home"),
            reverse("attendance"),
            reverse("attendance_section", args=[self.section.pk]),
            reverse("marks_parent"),
            reverse("marks_report_card", args=[self.child.pk]),
            reverse("timetable"),
            reverse("timetable_child"),
            reverse("timetable_print_class", args=[self.section.pk]),
            reverse("announcements"),
            reverse("leave"),
            reverse("leave_detail", args=[leave.pk]),
            reverse("notifications"),
            reverse("notification_open", args=[note.pk]),
            reverse("settings"),
            reverse("privacy_notice"),
            reverse("password_change"),
            f"/workflow/{work.pk}/",
        ]
        for path in blocked:
            self._assert_gated(path)

        # Logout remains reachable.
        self.assertEqual(self.client.post(reverse("logout")).status_code, 302)

        # Parent cannot hold a platform API token / support lookup.
        with self.assertRaises(PermissionDenied):
            create_api_token(actor=self.parent, name="should-fail")
        api = APIClient(HTTP_HOST="admin.localhost")
        api.force_authenticate(user=self.parent)
        denied = api.get("/api/support/v1/consent/", {"school": "sunrise"})
        self.assertIn(denied.status_code, (401, 403))

    def test_b_new_notice_version_gates_again(self):
        record_consent_batch(
            school=self.school,
            parent=self.parent,
            notice=self.notice,
            decisions={ConsentPurpose.CORE_SCHOOL_SERVICE: True},
            source_ip="10.0.0.1",
        )
        self.assertFalse(parent_needs_consent(self.parent))
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)
        with tenant_context(self.school):
            nxt = PrivacyNotice.objects.create(
                school=self.school,
                version="2.0-draft",
                language="en",
                title="Updated",
                body="DRAFT",
                status=PrivacyNotice.Status.DRAFT,
            )
            publish_notice(school=self.school, notice=nxt, actor=self.admin)
        self.assertTrue(parent_needs_consent(self.parent))
        self._assert_gated(reverse("home"))
        self._assert_gated(reverse("marks_parent"))


class AppendOnlyConsentTests(PhaseCase):
    """(c) ConsentRecord append-only in model + admin."""

    def setUp(self):
        super().setUp()
        self.section = make_section(self.school, "6", "A")
        self.child = make_student(self.school, self.section, "Kid", "AO-1")
        self.parent = make_user(self.school, "Par", "par-ao@sunrise.test", User.Role.PARENT, "Pao")
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.child)
        self.notice = _publish(self.school, self.admin)
        record_consent_batch(
            school=self.school,
            parent=self.parent,
            notice=self.notice,
            decisions={ConsentPurpose.CORE_SCHOOL_SERVICE: True},
            source_ip="1.2.3.4",
        )
        self.row = ConsentRecord.objects.get(purpose=ConsentPurpose.CORE_SCHOOL_SERVICE)

    def test_c_no_update_or_delete_path(self):
        with self.assertRaises(ValidationError):
            self.row.decision = ConsentRecord.Decision.WITHDRAWN
            self.row.save()
        with self.assertRaises(ValidationError):
            self.row.delete()
        with self.assertRaises(ValidationError):
            ConsentRecord.objects.filter(pk=self.row.pk).update(decision="withdrawn")
        with self.assertRaises(ValidationError):
            ConsentRecord.objects.filter(pk=self.row.pk).delete()
        model_admin = admin.site._registry[ConsentRecord]
        self.assertFalse(model_admin.has_add_permission(None))
        self.assertFalse(model_admin.has_change_permission(None))
        self.assertFalse(model_admin.has_delete_permission(None))

    def test_c_withdrawal_creates_new_row(self):
        before = ConsentRecord.objects.filter(purpose=ConsentPurpose.WHATSAPP_UPDATES).count()
        record_consent_batch(
            school=self.school,
            parent=self.parent,
            notice=self.notice,
            decisions={ConsentPurpose.WHATSAPP_UPDATES: True},
            source_ip="1.2.3.4",
        )
        record_consent_batch(
            school=self.school,
            parent=self.parent,
            notice=self.notice,
            decisions={ConsentPurpose.WHATSAPP_UPDATES: False},
            source_ip="1.2.3.4",
        )
        self.assertEqual(
            ConsentRecord.objects.filter(purpose=ConsentPurpose.WHATSAPP_UPDATES).count(),
            before + 2,
        )


class OptionalConsentStopsUseTests(PhaseCase):
    """(d) Optional consent gates WhatsApp enqueue and AI helper."""

    def setUp(self):
        super().setUp()
        self.section = make_section(self.school, "6", "A")
        self.child = make_student(self.school, self.section, "Kid Opt", "OPT-1")
        self.parent = make_user(self.school, "Par Opt", "par-opt@sunrise.test", User.Role.PARENT, "Popt")
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.child)
        self.notice = _publish(self.school, self.admin)
        record_consent_batch(
            school=self.school,
            parent=self.parent,
            notice=self.notice,
            decisions={ConsentPurpose.CORE_SCHOOL_SERVICE: True},
            source_ip="1.1.1.1",
        )

    def test_d_whatsapp_and_ai_require_consent(self):
        # Checked by school.privacy.parent_allows_purpose / ai_features_allowed_for_child
        # and school.notify.enqueue_notification (WHATSAPP channel skip).
        self.assertFalse(
            parent_allows_purpose(self.parent, self.child, ConsentPurpose.WHATSAPP_UPDATES)
        )
        self.assertFalse(ai_features_allowed_for_child(parent=self.parent, student=self.child))
        enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.ABSENCE_MARKED,
            title="Absent",
            body="Body",
            idempotency_key="wa-1",
            source_type="student",
            source_id=self.child.pk,
            channels={NotificationDelivery.Channel.WHATSAPP},
        )
        self.assertEqual(
            NotificationDelivery.objects.filter(channel=NotificationDelivery.Channel.WHATSAPP).count(),
            0,
        )
        record_consent_batch(
            school=self.school,
            parent=self.parent,
            notice=self.notice,
            decisions={
                ConsentPurpose.WHATSAPP_UPDATES: True,
                ConsentPurpose.AI_FEATURES: True,
            },
            source_ip="1.1.1.1",
        )
        self.assertTrue(
            parent_allows_purpose(self.parent, self.child, ConsentPurpose.WHATSAPP_UPDATES)
        )
        self.assertTrue(ai_features_allowed_for_child(parent=self.parent, student=self.child))
        enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.ABSENCE_MARKED,
            title="Absent",
            body="Body",
            idempotency_key="wa-2",
            source_type="student",
            source_id=self.child.pk,
            channels={NotificationDelivery.Channel.WHATSAPP},
        )
        self.assertEqual(
            NotificationDelivery.objects.filter(channel=NotificationDelivery.Channel.WHATSAPP).count(),
            1,
        )
        record_consent_batch(
            school=self.school,
            parent=self.parent,
            notice=self.notice,
            decisions={
                ConsentPurpose.WHATSAPP_UPDATES: False,
                ConsentPurpose.AI_FEATURES: False,
            },
            source_ip="1.1.1.1",
        )
        self.assertFalse(
            parent_allows_purpose(self.parent, self.child, ConsentPurpose.WHATSAPP_UPDATES)
        )
        self.assertFalse(ai_features_allowed_for_child(parent=self.parent, student=self.child))
        enqueue_notification(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.ABSENCE_MARKED,
            title="Absent",
            body="Body",
            idempotency_key="wa-3",
            source_type="student",
            source_id=self.child.pk,
            channels={NotificationDelivery.Channel.WHATSAPP},
        )
        self.assertEqual(
            NotificationDelivery.objects.filter(channel=NotificationDelivery.Channel.WHATSAPP).count(),
            1,
        )


class ConsentHistoryIsolationTests(PhaseCase):
    """(e) Parent sees only own consent history."""

    def setUp(self):
        super().setUp()
        self.section = make_section(self.school, "6", "A")
        self.child_a = make_student(self.school, self.section, "Child A", "HIST-A", "1")
        self.child_b = make_student(self.school, self.section, "Child B", "HIST-B", "2")
        self.parent_a = make_user(self.school, "Parent A", "pa@sunrise.test", User.Role.PARENT, "Pha")
        self.parent_b = make_user(self.school, "Parent B", "pb@sunrise.test", User.Role.PARENT, "Phb")
        ParentLink.objects.create(school=self.school, parent=self.parent_a, student=self.child_a)
        ParentLink.objects.create(school=self.school, parent=self.parent_b, student=self.child_b)
        notice = _publish(self.school, self.admin)
        for parent, child in ((self.parent_a, self.child_a), (self.parent_b, self.child_b)):
            record_consent_batch(
                school=self.school,
                parent=parent,
                notice=notice,
                decisions={ConsentPurpose.CORE_SCHOOL_SERVICE: True},
                source_ip="9.9.9.9",
            )
        with tenant_context(self.other):
            other_section = make_section(self.other, "6", "A")
            other_child = make_student(self.other, other_section, "Other Child", "HIST-O")
            other_parent = make_user(
                self.other, "Other Parent", "op@lakeview.test", User.Role.PARENT, "Pho"
            )
            ParentLink.objects.create(school=self.other, parent=other_parent, student=other_child)
            other_notice = _publish(self.other, other_parent)
            # publish needs school actor — use platform-ish; other school has no admin in PhaseCase
            # Force publish with other_parent as actor for audit only.
            record_consent_batch(
                school=self.other,
                parent=other_parent,
                notice=other_notice,
                decisions={ConsentPurpose.CORE_SCHOOL_SERVICE: True},
                source_ip="8.8.8.8",
            )
            self.other_parent = other_parent

    def test_e_history_is_own_rows_only(self):
        client = Client(HTTP_HOST="sunrise.localhost")
        client.force_login(self.parent_a)
        response = client.get(reverse("consent_history"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("Child A", body)
        self.assertNotIn("Child B", body)
        self.assertNotIn("Other Child", body)
        # Other school host: this parent is denied (403) — not their school.
        foreign = Client(HTTP_HOST="lakeview.localhost")
        foreign.force_login(self.parent_a)
        denied = foreign.get(reverse("consent_history"))
        self.assertEqual(denied.status_code, 403)


class ConsentOfficeCsvVerificationTests(PhaseCase):
    """(f) Office CSV school-scoped, neutralized, role-gated."""

    def setUp(self):
        super().setUp()
        self.section = make_section(self.school, "6", "A")
        self.child = make_student(self.school, self.section, "+Inject", "CSV-1")
        self.child.full_name = "=1+1"
        self.child.admission_number = "@cmd"
        self.child.save(update_fields=["full_name", "admission_number"])
        self.parent = make_user(self.school, "-Hack", "csv-p@sunrise.test", User.Role.PARENT, "Pcsv2")
        self.parent.full_name = "-Hack"
        self.parent.save(update_fields=["full_name"])
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.child)
        _publish(self.school, self.admin)
        with tenant_context(self.other):
            other_section = make_section(self.other, "6", "A")
            make_student(self.other, other_section, "Other School Kid", "CSV-O")

    def test_f_csv_scope_neutralize_roles(self):
        response = self.client.get(reverse("consent_office_csv"), {"section": self.section.pk})
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("'=1+1", body)
        self.assertIn("'@cmd", body)
        self.assertIn("'-Hack", body)
        self.assertNotIn("Other School Kid", body)
        teacher = make_user(self.school, "Teach", "tcsv@sunrise.test", User.Role.TEACHER, "Tcsv2")
        parent_client = Client(HTTP_HOST="sunrise.localhost")
        parent_client.force_login(self.parent)
        self.assertIn(
            parent_client.get(reverse("consent_office_csv"), {"section": self.section.pk}).status_code,
            (403, 302),
        )
        teacher_client = Client(HTTP_HOST="sunrise.localhost")
        teacher_client.force_login(teacher)
        self.assertIn(
            teacher_client.get(reverse("consent_office_csv"), {"section": self.section.pk}).status_code,
            (403, 302),
        )


class ExportVerificationTests(PhaseCase):
    """(g)(j) Export tech-only, reference, scoped, one-time, no secrets."""

    def setUp(self):
        super().setUp()
        self.tech, _ = platform_user("expt", User.Role.PLATFORM_SUPERUSER)
        self.section = make_section(self.school, "6", "A")
        self.student = make_student(self.school, self.section, "Export Kid", "EXV-1")
        with tenant_context(self.other):
            sec = make_section(self.other, "6", "A")
            make_student(self.other, sec, "Secret Other", "EXV-O")

    @override_settings(KAROBAPAAR_EXPORT_ROOT="/tmp/karobapaar-exports-verify")
    def test_g_export_zip_every_file_clean(self):
        Path("/tmp/karobapaar-exports-verify").mkdir(parents=True, exist_ok=True)
        with self.assertRaises(PermissionDenied):
            request_school_export(actor=self.admin, school=self.school, request_reference="REQ-OK")
        with self.assertRaises(DataRightsError):
            request_school_export(actor=self.tech, school=self.school, request_reference="ab")
        before_school = SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.DATA_EXPORT).count()
        before_plat = PlatformAuditEvent.objects.filter(action="data_export").count()
        job = request_school_export(actor=self.tech, school=self.school, request_reference="REQ-OK-99")
        self.assertEqual(
            SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.DATA_EXPORT).count(),
            before_school + 1,
        )
        self.assertEqual(
            PlatformAuditEvent.objects.filter(action="data_export").count(),
            before_plat + 1,
        )
        audit = SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.DATA_EXPORT).latest("pk")
        self.assertNotIn("Export Kid", audit.note)
        self.assertNotIn(PASSWORD, str(audit.new_value))
        forbidden = (
            "password_hash",
            "argon2",
            "pbkdf2_sha256",
            "totp",
            "recovery code",
            "secret other",
        )
        with zipfile.ZipFile(job.file_path) as zf:
            self.assertTrue(zf.namelist())
            for name in zf.namelist():
                text = zf.read(name).decode(errors="ignore").lower()
                for bad in forbidden:
                    self.assertNotIn(bad, text, msg=f"{name} contains {bad}")
                # No password column / hash material.
                header = text.splitlines()[0] if text else ""
                self.assertNotIn("password", header)
            students = zf.read("students.csv").decode()
            self.assertIn("Export Kid", students)
            self.assertNotIn("Secret Other", students)
        got = get_export_for_download(actor=self.tech, token=job.token)
        self.assertEqual(got.pk, job.pk)
        with self.assertRaises(DataRightsError):
            get_export_for_download(actor=self.tech, token=job.token)
        job.expires_at = timezone.now() - timedelta(hours=1)
        job.downloaded_at = None
        job.status = job.Status.READY
        job.save(update_fields=["expires_at", "downloaded_at", "status"])
        with self.assertRaises(DataRightsError):
            get_export_for_download(actor=self.tech, token=job.token)


class PurgeVerificationTests(PhaseCase):
    """(h)(i)(j) Child/school purge, hold, dispute, other school safe."""

    def setUp(self):
        super().setUp()
        self.tech, _ = platform_user("purgev", User.Role.PLATFORM_SUPERUSER)
        self.section = make_section(self.school, "6", "A")
        self.student = make_student(self.school, self.section, "Purge Child", "PUR-1")
        self.parent = make_user(self.school, "Purge Parent", "pp@sunrise.test", User.Role.PARENT, "Ppur")
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.student)
        work = create_item(
            school=self.school,
            kind=WorkItem.Kind.ATTENDANCE,
            title="Att",
            section=self.section,
            actor=self.admin,
            owner=self.admin,
        )
        AttendanceMark.objects.create(
            school=self.school, work_item=work, student=self.student, status=AttendanceMark.Status.PRESENT
        )
        marks_item = create_item(
            school=self.school,
            kind=WorkItem.Kind.MARKS,
            title="Marks",
            section=self.section,
            actor=self.admin,
            owner=self.admin,
        )
        MarkEntry.objects.create(
            school=self.school,
            work_item=marks_item,
            student=self.student,
            status=MarkEntry.Status.SCORED,
            marks=88,
        )
        LeaveRequest.objects.create(
            school=self.school,
            kind=LeaveRequest.Kind.STUDENT,
            status=LeaveRequest.Status.APPROVED,
            student=self.student,
            from_date=timezone.localdate(),
            to_date=timezone.localdate(),
            reason="Family",
            submitted_by=self.parent,
        )
        Notification.objects.create(
            school=self.school,
            recipient=self.parent,
            event_type=Notification.EventType.ABSENCE_MARKED,
            title="Purge Child was marked absent",
            body="Purge Child was marked absent on today.",
            idempotency_key="purge-note",
            source_type="student",
            source_id=self.student.pk,
        )
        with tenant_context(self.other):
            other_section = make_section(self.other, "6", "A")
            self.other_student = make_student(self.other, other_section, "Keep Me", "PUR-O")

    def test_h_child_purge_anonymises_keeps_aggregates(self):
        hold = start_child_deletion_hold(
            actor=self.tech,
            school=self.school,
            student=self.student,
            request_reference="PURGE-REQ-1",
        )
        audit = SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.CHILD_DELETE_HOLD).latest("pk")
        self.assertNotIn("Purge Child", audit.note)
        with self.assertRaises(DataRightsError):
            purge_child_personal_data(actor=self.tech, hold=hold)
        hold.dispute_open = True
        hold.hold_until = timezone.now() - timedelta(hours=1)
        hold.save(update_fields=["dispute_open", "hold_until"])
        with self.assertRaises(DataRightsError):
            purge_child_personal_data(actor=self.tech, hold=hold)
        hold.dispute_open = False
        hold.save(update_fields=["dispute_open"])
        purge_child_personal_data(actor=self.tech, hold=hold)
        self.student.refresh_from_db()
        self.assertEqual(self.student.full_name, f"Removed student {self.student.pk}")
        self.assertEqual(self.student.guardian_name, "")
        self.assertEqual(self.student.guardian_phone, "")
        self.assertTrue(self.student.admission_number.startswith("REMOVED-"))
        self.assertIsNotNone(self.student.personal_data_purged_at)
        self.assertEqual(AttendanceMark.objects.filter(student=self.student).count(), 1)
        self.assertEqual(MarkEntry.objects.filter(student=self.student).count(), 1)
        self.assertEqual(LeaveRequest.objects.filter(student=self.student).count(), 1)
        note = Notification.objects.get(idempotency_key="purge-note")
        self.assertNotIn("Purge Child", note.title)
        self.assertNotIn("Purge Child", note.body)
        purge_audit = SchoolAuditEvent.objects.filter(
            action=SchoolAuditEvent.Action.CHILD_DELETE_PURGE
        ).latest("pk")
        self.assertNotIn("Purge Child", purge_audit.note)
        self.assertNotIn("Family", str(purge_audit.new_value))

    def test_h2_child_purge_leaves_no_name_or_parent_contact_in_text(self):
        """After purge, scan every text/JSON field for child name and parent phone/email."""
        from school.models import (
            Announcement,
            NotificationDelivery,
            ReportCard,
            SecurityEvent,
        )
        from workflow.models import AuditEvent

        child_name = "ZyxwvPurgeChild99"
        parent_email = "zyxwv.parent99@example.test"
        parent_phone = "9111999888"
        self.student.full_name = child_name
        self.student.guardian_name = "ZyxwvGuardian99"
        self.student.guardian_phone = parent_phone
        self.student.save(update_fields=["full_name", "guardian_name", "guardian_phone"])
        self.parent.email = parent_email
        self.parent.phone = parent_phone
        self.parent.full_name = "ZyxwvParent99"
        self.parent.save(update_fields=["email", "phone", "full_name"])

        leave = LeaveRequest.objects.get(student=self.student)
        leave.reason = f"{child_name} visiting grandma — call {parent_phone}"
        leave.decision_reason = f"Approved for {child_name}; email {parent_email}"
        leave.save(update_fields=["reason", "decision_reason", "updated_at"])

        note = Notification.objects.get(idempotency_key="purge-note")
        note.title = f"{child_name} was marked absent"
        note.body = f"Contact {parent_email} or {parent_phone} about {child_name}."
        note.save(update_fields=["title", "body"])
        NotificationDelivery.objects.create(
            school=self.school,
            notification=note,
            channel=NotificationDelivery.Channel.EMAIL,
            status=NotificationDelivery.Status.FAILED,
            last_error=f"bounce {parent_email} for {child_name}",
            idempotency_key="purge-del-err",
        )

        Announcement.objects.create(
            school=self.school,
            title=f"Well done {child_name}",
            body=f"Please email {parent_email}",
            audience=Announcement.Audience.SCHOOL,
            status=Announcement.Status.PUBLISHED,
            publish_at=timezone.now(),
            attachment_name=f"{child_name}-photo.pdf",
            attachment_path=f"/media/{child_name}.pdf",
            created_by=self.admin,
        )

        report_item = create_item(
            school=self.school,
            kind=WorkItem.Kind.REPORT_CARD,
            title=f"Report for {child_name}",
            section=self.section,
            actor=self.admin,
            owner=self.admin,
            student=self.student,
            academic_year="2025-26",
            term="1",
        )
        card = report_item.report_card
        card.snapshot = {"student_name": child_name, "parent_email": parent_email}
        card.save(update_fields=["snapshot"])

        att = WorkItem.objects.filter(school=self.school, kind=WorkItem.Kind.ATTENDANCE).first()
        att.reason = f"Opened for {child_name}"
        att.save(update_fields=["reason"])
        AuditEvent.objects.create(
            school=self.school,
            item=att,
            actor=self.admin,
            action=AuditEvent.Action.EDIT,
            note=f"Edited register mentioning {child_name} and {parent_phone}",
            new_value={"comment": f"call {parent_email}"},
        )
        SecurityEvent.objects.create(
            school=self.school,
            actor=self.admin,
            username=self.admin.username,
            action=SecurityEvent.Action.LOGIN_SUCCEEDED,
            note=f"Support looked up {child_name}",
        )
        SchoolAuditEvent.objects.create(
            school=self.school,
            actor=self.admin,
            action=SchoolAuditEvent.Action.SETTINGS_CHANGE,
            note=f"Ticket about {child_name}",
            new_value={"hint": parent_email},
        )

        hold = start_child_deletion_hold(
            actor=self.tech,
            school=self.school,
            student=self.student,
            request_reference="PURGE-SWEEP-1",
        )
        hold.hold_until = timezone.now() - timedelta(hours=1)
        hold.save(update_fields=["hold_until"])
        purge_child_personal_data(actor=self.tech, hold=hold)

        needles = [child_name, parent_email, parent_phone, "ZyxwvGuardian99", "ZyxwvParent99"]
        hits = scan_personal_text_hits(
            school=self.school,
            needles=needles,
            ignore_user_ids={self.parent.pk},
        )
        self.assertEqual(hits, [], msg=f"Unexpected personal text after purge: {hits}")
        # Living parent account keeps email/phone by design.
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.email, parent_email)
        self.assertEqual(self.parent.phone, parent_phone)
        # Aggregates remain.
        self.assertEqual(AttendanceMark.objects.filter(student=self.student).count(), 1)
        self.assertEqual(MarkEntry.objects.filter(student=self.student).count(), 1)
        leave.refresh_from_db()
        self.assertNotIn(child_name, leave.reason)
        self.assertNotIn(parent_email, leave.decision_reason)

    def test_i_school_purge_leaves_other_school(self):
        hold = start_school_deletion_hold(
            actor=self.tech,
            school=self.school,
            request_reference="SCH-PURGE-1",
            checklist={"backups_noted": True, "admin_confirmed": True},
        )
        signoff_school_deletion(
            actor=self.tech,
            hold=hold,
            checklist={"backups_noted": True, "admin_confirmed": True, "retention_days": 365},
        )
        hold.hold_until = timezone.now() - timedelta(hours=1)
        hold.save(update_fields=["hold_until"])
        purge_school_personal_data(actor=self.tech, hold=hold)
        self.student.refresh_from_db()
        self.assertTrue(self.student.full_name.startswith("Removed student"))
        self.other_student.refresh_from_db()
        self.assertEqual(self.other_student.full_name, "Keep Me")
        hold.refresh_from_db()
        self.assertEqual(hold.status, SchoolDeletionHold.Status.PURGED)
        audit = SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.SCHOOL_DELETE_PURGE).latest(
            "pk"
        )
        self.assertNotIn("Purge Child", audit.note)


class SupportConsentApiVerificationTests(PhaseCase):
    """(l) Support consent API GET-only, tech-only, scoped, audited, counts."""

    def setUp(self):
        super().setUp()
        self.support, self.device = platform_user("supv", User.Role.PLATFORM_SUPPORT)
        panel = Client(HTTP_HOST="admin.localhost")
        panel.force_login(self.support)
        confirm_otp(panel, self.device)
        self.support.is_verified = lambda: True
        _token, raw = create_api_token(actor=self.support, name="consent-v")
        self.api = APIClient(HTTP_HOST="admin.localhost")
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        self.section = make_section(self.school, "6", "A")
        child = make_student(self.school, self.section, "Counted Kid", "SUPV-1")
        parent = make_user(self.school, "Counted Parent", "cp@sunrise.test", User.Role.PARENT, "Psupv")
        ParentLink.objects.create(school=self.school, parent=parent, student=child)
        _publish(self.school, self.admin)

    def test_l_support_consent_counts_only(self):
        before = PlatformAuditEvent.objects.count()
        self.assertEqual(
            self.api.post("/api/support/v1/consent/", {"school": "sunrise"}).status_code,
            405,
        )
        response = self.api.get("/api/support/v1/consent/", {"school": "sunrise"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        blob = str(body)
        self.assertIn("missing_count", blob)
        self.assertNotIn("Counted Kid", blob)
        self.assertNotIn("Counted Parent", blob)
        self.assertNotIn("@sunrise", blob)
        self.assertEqual(PlatformAuditEvent.objects.count(), before + 1)
        school_api = APIClient(HTTP_HOST="admin.localhost")
        school_api.force_authenticate(user=self.admin)
        self.assertIn(
            school_api.get("/api/support/v1/consent/", {"school": "sunrise"}).status_code,
            (401, 403),
        )


class BrandAndRetentionTests(PhaseCase):
    """(k)(m) Brand settings in UI/email; backup retention documented+enforced."""

    @override_settings(
        BRAND_NAME="Verify Brand",
        SUPPORT_EMAIL="verify@brand.test",
        SUPPORT_HOURS="10–16",
        LEGAL_ENTITY="Verify Legal Co",
    )
    def test_m_brand_in_title_footer_email(self):
        import os
        from unittest.mock import patch

        mail_path = "/tmp/karobapaar-brand-verify-email.log"
        Path(mail_path).write_text("")
        response = self.client.get(reverse("home"))
        self.assertContains(response, "Verify Brand")
        self.assertContains(response, "verify@brand.test")
        self.assertContains(response, "Verify Legal Co")
        self.assertIn("<title>", response.content.decode())
        parent = make_user(self.school, "Brand P", "brandp@sunrise.test", User.Role.PARENT, "Pbrand")
        parent.email = "brandp@sunrise.test"
        parent.save(update_fields=["email"])
        note = enqueue_notification(
            school=self.school,
            recipient=parent,
            event_type=Notification.EventType.ABSENCE_MARKED,
            title="Hello brand",
            body="Body",
            idempotency_key="brand-mail-1",
            channels={NotificationDelivery.Channel.EMAIL},
        )
        self.assertIsNotNone(note)
        delivery = note.deliveries.get()
        with patch.dict(os.environ, {"NOTIFY_EMAIL_BACKEND": "console", "NOTIFY_EMAIL_FILE": mail_path}):
            process_one(delivery)
        mail = Path(mail_path).read_text()
        self.assertIn("[Verify Brand] Hello brand", mail)
    def test_k_backup_retention_documented_and_enforced_in_script(self):
        from django.conf import settings

        self.assertEqual(settings.BACKUP_RETENTION_DAYS, 14)
        script = (settings.BASE_DIR / "deploy/backup/backup.sh").read_text()
        self.assertIn('RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"', script)
        self.assertIn("retiring", script)
        docs = (settings.BASE_DIR / "docs/privacy-and-legal-todo.md").read_text()
        self.assertIn("BACKUP_RETENTION_DAYS", docs)
        self.assertIn("14", docs)
