"""Multi-school isolation, username login, subscription access, and the platform API."""

import json
import secrets
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp.oath import TOTP
from django_otp.plugins.otp_totp.models import TOTPDevice
from rest_framework.test import APIClient

from karobapaar.platform.models import ApiToken, PlatformAuditEvent
from karobapaar.platform.services import create_api_token, mark_paid
from school.accounts import generate_username
from school.models import (
    AttendanceMark,
    ParentLink,
    School,
    SchoolSettings,
    Section,
    SecurityEvent,
    Student,
    SubscriptionPayment,
    Teacher,
    User,
)
from school.tenancy import TenantModel, TenantNotSet, tenant_context
from school.tests.test_phase1 import PASSWORD, make_section, make_student, make_teacher, make_user, open_school
from workflow.models import AuditEvent, WorkItem
from workflow.services import WorkflowError, create_item, submit

NEW_PASSWORD = f"N-{secrets.token_urlsafe(18)}"

UserModel = get_user_model()


def _without_csrf(content):
    import re

    text = content.decode()
    text = re.sub(r'csrfmiddlewaretoken" value="[^"]+"', 'csrfmiddlewaretoken" value="token"', text)
    text = re.sub(r'X-CSRFToken": "[^"]+"', 'X-CSRFToken": "token"', text)
    return text


def platform_user(username, role, can_pay=False):
    user = User(
        username=username,
        full_name=username,
        role=role,
        is_staff=True,
        must_change_password=False,
        can_record_payment=can_pay,
    )
    user.set_password(PASSWORD)
    user.save()
    device = TOTPDevice.objects.create(user=user, name="test", confirmed=True)
    return user, device


def confirm_otp(client, device):
    code = f"{TOTP(device.bin_key).token():06d}"
    response = client.post(reverse("platform_otp"), {"token": code})
    return response


class PhaseCase(TestCase):
    def setUp(self):
        self.school = open_school("Sunrise Public School", "sunrise")
        self.other = open_school("Lakeview Academy", "lakeview")
        self._ctx = tenant_context(self.school)
        self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        self.client.defaults["HTTP_HOST"] = "sunrise.localhost"
        self.admin = make_user(self.school, "Aditi Sharma", "aditi@sunrise.test", User.Role.ADMIN, "A184220")
        self.teacher = make_teacher(self.school, "Ananya Iyer", "ananya@sunrise.test", "T-1",).user
        self.client.force_login(self.admin)


class IsolationTests(PhaseCase):
    def _pair(self, build):
        with tenant_context(self.school):
            left = build(self.school, "a")
        with tenant_context(self.other):
            right = build(self.other, "b")
        return left, right

    def test_every_tenant_model_hides_the_other_school_and_raises_without_one(self):
        admin_b = None
        with tenant_context(self.other):
            admin_b = make_user(self.other, "Kiran Desai", "kiran@lakeview.test", User.Role.ADMIN, "A184220")
            teacher_b = make_teacher(self.other, "Other Teacher", "ot@lakeview.test", "T-9")
            section_b = make_section(self.other, "4", "A", teacher_b)
            student_b = make_student(self.other, section_b, "Hidden", "LA-1")

        def settings_row(school, _mark):
            return SchoolSettings.objects.create(school=school)

        def teacher_row(school, mark):
            return make_teacher(school, f"Teacher {mark}", f"{mark}@teacher.test", f"E-{mark}")

        def section_row(school, mark):
            return make_section(school, "9", mark[:1].upper())

        def student_row(school, mark):
            section = make_section(school, "3", mark[:1].upper())
            return make_student(school, section, f"Pupil {mark}", f"ADM-{mark}", roll=mark)

        def attendance_row(school, mark):
            section = Section.objects.filter(school=school).first() or make_section(school, "2", "Z")
            owner = self.admin if school == self.school else admin_b
            return create_item(
                actor=owner,
                owner=owner,
                school=school,
                kind=WorkItem.Kind.ATTENDANCE,
                title=f"Register {mark}",
                section=section,
                day=timezone.localdate(),
            )

        def mark_row(school, mark):
            item = (
                WorkItem.objects.filter(school=school, kind=WorkItem.Kind.ATTENDANCE).first()
                or attendance_row(school, mark)
            )
            student = Student.objects.filter(school=school).first() or student_row(school, mark)
            return AttendanceMark.objects.create(
                school=school,
                work_item=item,
                student=student,
                status=AttendanceMark.Status.PRESENT,
            )

        def parent_row(school, mark):
            parent = make_user(
                school,
                f"Parent {mark}",
                f"parent-{mark}@parent.test",
                User.Role.PARENT,
                f"P{mark}00001",
            )
            student = Student.objects.filter(school=school).first() or student_row(school, mark)
            return ParentLink.objects.create(school=school, parent=parent, student=student)

        def payment_row(school, mark):
            today = timezone.localdate()
            return SubscriptionPayment.objects.create(
                school=school,
                amount="100.00",
                paid_on=today,
                period_start=today,
                period_end=today,
                reference=f"ref-{mark}",
                recorded_by=None,
            )

        def work_row(school, mark):
            owner = self.teacher if school == self.school else teacher_b.user
            return create_item(
                actor=owner,
                owner=owner,
                school=school,
                kind=WorkItem.Kind.MARKS,
                title=f"Marks {mark}",
            )

        def audit_row(school, mark):
            item = WorkItem.objects.filter(school=school).first() or work_row(school, mark)
            return item.events.get()

        def calendar_row(school, mark):
            from school.models import CalendarEntry

            return CalendarEntry.objects.create(
                school=school,
                name=f"Holiday {mark}",
                entry_type=CalendarEntry.EntryType.HOLIDAY,
                start_date=timezone.localdate(),
                end_date=timezone.localdate(),
            )

        def school_audit_row(school, mark):
            from school.models import SchoolAuditEvent

            return SchoolAuditEvent.objects.create(
                school=school,
                actor=None,
                action=SchoolAuditEvent.Action.SETTINGS_CHANGE,
                note=f"note-{mark}",
                old_value={"x": 1},
                new_value={"x": 2},
            )

        def period_row(school, mark):
            from datetime import time

            from school.models import Period

            return Period.objects.create(
                school=school,
                number=10 + (ord(mark[0]) % 40),
                name=f"Period {mark}",
                start_time=time(9, 0),
                end_time=time(9, 45),
            )

        def subject_row(school, mark):
            from school.models import Subject

            return Subject.objects.create(school=school, name=f"Subject {mark}", code=f"S{mark[:3].upper()}")

        def teacher_subject_row(school, mark):
            from school.models import Subject, TeacherSubject

            teacher = Teacher.objects.filter(school=school).first() or teacher_row(school, mark)
            subject = Subject.objects.filter(school=school).first() or subject_row(school, mark)
            return TeacherSubject.objects.create(school=school, teacher=teacher, subject=subject)

        def timetable_slot_row(school, mark):
            from datetime import time

            from school.models import Period, Subject, TimetableSlot

            owner = self.admin if school == self.school else admin_b
            section = Section.objects.filter(school=school).first() or make_section(school, "8", mark[:1].upper())
            item = create_item(
                actor=owner,
                owner=owner,
                school=school,
                kind=WorkItem.Kind.TIMETABLE,
                title=f"Timetable {mark}",
                section=section,
            )
            period = Period.objects.filter(school=school).first() or Period.objects.create(
                school=school,
                number=20 + (ord(mark[0]) % 30),
                name=f"P-{mark}",
                start_time=time(10, 0),
                end_time=time(10, 45),
            )
            subject = Subject.objects.filter(school=school).first() or subject_row(school, mark)
            teacher = Teacher.objects.filter(school=school).first() or teacher_row(school, mark)
            return TimetableSlot.objects.create(
                school=school,
                work_item=item,
                section=section,
                weekday=0,
                period=period,
                subject=subject,
                teacher=teacher,
            )

        def substitution_row(school, mark):
            from school.models import Substitution

            slot = timetable_slot_row(school, mark)
            return Substitution.objects.create(
                school=school,
                day=timezone.localdate(),
                section=slot.section,
                period=slot.period,
                subject=slot.subject,
                absent_teacher=slot.teacher,
                substitute=teacher_row(school, f"sub-{mark}"),
                assigned_by=self.admin if school == self.school else admin_b,
            )

        def exam_row(school, mark):
            from school.models import Exam

            return Exam.objects.create(
                school=school,
                academic_year="2025-26",
                name=f"Exam {mark}",
                term="1",
                weight="10",
            )

        def exam_subject_row(school, mark):
            from school.models import Exam, ExamSubject, Subject

            exam = Exam.objects.filter(school=school).first() or exam_row(school, mark)
            subject = Subject.objects.filter(school=school).first() or subject_row(school, mark)
            return ExamSubject.objects.create(
                school=school, exam=exam, subject=subject, max_marks="100"
            )

        def marks_sheet_row(school, mark):
            from school.models import Exam, MarksSheet, Subject

            owner = self.admin if school == self.school else admin_b
            section = Section.objects.filter(school=school).first() or make_section(school, "7", mark[:1].upper())
            exam = Exam.objects.filter(school=school).first() or exam_row(school, mark)
            subject = Subject.objects.filter(school=school).first() or subject_row(school, mark)
            item = create_item(
                actor=owner,
                owner=owner,
                school=school,
                kind=WorkItem.Kind.MARKS,
                title=f"Sheet {mark}",
                section=section,
                exam=exam,
                subject=subject,
            )
            return item.marks_sheet

        def mark_entry_row(school, mark):
            from school.models import MarkEntry, MarksSheet

            sheet = MarksSheet.objects.filter(school=school).first() or marks_sheet_row(school, mark)
            student = Student.objects.filter(school=school, section=sheet.section).first()
            if student is None:
                student = student_row(school, mark)
            existing = MarkEntry.objects.filter(work_item=sheet.work_item, student=student).first()
            if existing:
                return existing
            return MarkEntry.objects.create(
                school=school,
                work_item=sheet.work_item,
                student=student,
                status=MarkEntry.Status.SCORED,
                marks="50",
            )

        def grade_scale_row(school, mark):
            from school.models import GradeScale

            return GradeScale.objects.create(school=school, name=f"Scale {mark}", pass_mark="33")

        def grade_band_row(school, mark):
            from school.models import GradeBand, GradeScale

            scale = GradeScale.objects.filter(school=school).first() or grade_scale_row(school, mark)
            return GradeBand.objects.create(
                school=school,
                scale=scale,
                code=f"G{mark[:1].upper()}",
                min_percent="90",
                max_percent="100",
            )

        def report_card_row(school, mark):
            from school.models import ReportCard

            owner = self.admin if school == self.school else admin_b
            student = Student.objects.filter(school=school).first() or student_row(school, mark)
            item = create_item(
                actor=owner,
                owner=owner,
                school=school,
                kind=WorkItem.Kind.REPORT_CARD,
                title=f"Card {mark}",
                section=student.section,
                student=student,
                academic_year="2025-26",
                term=f"T{mark[:1]}",
            )
            return item.report_card

        def co_scholastic_row(school, mark):
            from school.models import CoScholasticGrade

            student = Student.objects.filter(school=school).first() or student_row(school, mark)
            return CoScholasticGrade.objects.create(
                school=school,
                student=student,
                academic_year="2025-26",
                term="1",
                area=CoScholasticGrade.Area.ART,
                grade="A",
            )

        def release_schedule_row(school, mark):
            from school.models import ReleaseSchedule

            return ReleaseSchedule.objects.create(
                school=school,
                academic_year="2025-26",
                term=f"R{mark[:1]}",
            )

        def student_section_history_row(school, mark):
            from school.models import StudentSectionHistory

            student = Student.objects.filter(school=school).first() or student_row(school, mark)
            other = make_section(school, "8", mark[:1].upper())
            return StudentSectionHistory.objects.create(
                school=school,
                student=student,
                from_section=student.section,
                to_section=other,
                moved_by=None,
                note=f"move-{mark}",
            )

        def bulk_import_batch_row(school, mark):
            from school.models import BulkImportBatch

            actor = self.admin if school == self.school else admin_b
            return BulkImportBatch.objects.create(
                school=school,
                kind=BulkImportBatch.Kind.TEACHERS,
                status=BulkImportBatch.Status.PREVIEW,
                mode=BulkImportBatch.Mode.SKIP,
                row_count=0,
                error_count=0,
                preview=[],
                created_by=actor,
                expires_at=timezone.now() + timedelta(hours=1),
            )

        def credentials_sheet_row(school, mark):
            from school.models import BulkImportBatch, CredentialsSheet

            batch = (
                BulkImportBatch.objects.filter(school=school).first()
                or bulk_import_batch_row(school, mark)
            )
            if hasattr(batch, "credentials_sheet"):
                return batch.credentials_sheet
            return CredentialsSheet.objects.create(
                school=school,
                batch=batch,
                token=f"tok-{school.pk}-{mark}",
                payload="signed",
                created_by=batch.created_by,
                expires_at=timezone.now() + timedelta(hours=1),
            )

        def announcement_row(school, mark):
            from school.models import Announcement

            actor = self.admin if school == self.school else admin_b
            return Announcement.objects.create(
                school=school,
                title=f"Notice {mark}",
                body="Body",
                audience=Announcement.Audience.SCHOOL,
                status=Announcement.Status.PUBLISHED,
                publish_at=timezone.now(),
                created_by=actor,
            )

        def announcement_target_row(school, mark):
            from school.models import Announcement, AnnouncementTarget

            actor = self.admin if school == self.school else admin_b
            announcement = Announcement.objects.create(
                school=school,
                title=f"Targeted {mark}",
                body="Body",
                audience=Announcement.Audience.SECTIONS,
                status=Announcement.Status.DRAFT,
                created_by=actor,
            )
            section = Section.objects.filter(school=school).first() or section_row(school, mark)
            return AnnouncementTarget.objects.create(
                school=school, announcement=announcement, section=section
            )

        def announcement_read_row(school, mark):
            from school.models import Announcement, AnnouncementRead

            actor = self.admin if school == self.school else admin_b
            announcement = (
                Announcement.objects.filter(school=school, audience="school").first()
                or announcement_row(school, mark)
            )
            return AnnouncementRead.objects.create(
                school=school, announcement=announcement, user=actor
            )

        def leave_request_row(school, mark):
            from school.models import LeaveRequest

            actor = self.admin if school == self.school else admin_b
            student = Student.objects.filter(school=school).first() or student_row(school, mark)
            parent = (
                User.objects.filter(school=school, role=User.Role.PARENT).first()
                or make_user(school, f"Parent {mark}", f"p{mark}@{school.slug}.test", User.Role.PARENT)
            )
            ParentLink.objects.get_or_create(school=school, parent=parent, student=student)
            return LeaveRequest.objects.create(
                school=school,
                kind=LeaveRequest.Kind.STUDENT,
                status=LeaveRequest.Status.SUBMITTED,
                student=student,
                from_date=timezone.localdate(),
                to_date=timezone.localdate(),
                reason=f"Leave {mark}",
                submitted_by=parent,
            )

        def notification_row(school, mark):
            from school.models import Notification

            recipient = self.admin if school == self.school else admin_b
            return Notification.objects.create(
                school=school,
                recipient=recipient,
                event_type=Notification.EventType.ANNOUNCEMENT_NEW,
                title=f"Hello {mark}",
                body="Body",
                idempotency_key=f"iso-notify-{school.pk}-{mark}",
            )

        def notification_delivery_row(school, mark):
            from school.models import Notification, NotificationDelivery

            recipient = self.admin if school == self.school else admin_b
            note = (
                Notification.objects.filter(school=school).first()
                or notification_row(school, mark)
            )
            return NotificationDelivery.objects.create(
                school=school,
                notification=note,
                channel=NotificationDelivery.Channel.IN_APP,
                status=NotificationDelivery.Status.SENT,
                idempotency_key=f"iso-del-{school.pk}-{mark}-{note.pk}",
            )

        def notification_preference_row(school, mark):
            from school.models import Notification, NotificationDelivery, NotificationPreference

            recipient = self.admin if school == self.school else admin_b
            return NotificationPreference.objects.create(
                school=school,
                user=recipient,
                event_type=Notification.EventType.LEAVE_DECIDED,
                channel=NotificationDelivery.Channel.EMAIL,
                enabled=False,
            )

        def notification_email_cap_counter_row(school, mark):
            from school.models import NotificationEmailCapCounter

            return NotificationEmailCapCounter.objects.create(
                school=school,
                day=timezone.localdate(),
                scope=f"iso-{mark}",
                count=0,
            )

        def ai_usage_row(school, mark):
            from school.models import AiUsage

            return AiUsage.objects.create(school=school, month=timezone.localdate().replace(day=1))

        def privacy_notice_row(school, mark):
            from school.models import PrivacyNotice

            return PrivacyNotice.objects.create(
                school=school,
                version=f"v-{mark}",
                language="en",
                title=f"Notice {mark}",
                body="DRAFT body",
                status=PrivacyNotice.Status.DRAFT,
            )

        def consent_record_row(school, mark):
            from school.models import ConsentPurpose, ConsentRecord, PrivacyNotice

            notice = (
                PrivacyNotice.objects.filter(school=school).first()
                or privacy_notice_row(school, mark)
            )
            if notice.status != PrivacyNotice.Status.PUBLISHED:
                notice.status = PrivacyNotice.Status.PUBLISHED
                notice.effective_on = timezone.localdate()
                notice.published_at = timezone.now()
                notice.save(update_fields=["status", "effective_on", "published_at"])
            student = Student.objects.filter(school=school).first() or student_row(school, mark)
            parent = (
                User.objects.filter(school=school, role=User.Role.PARENT).first()
                or make_user(school, f"ParentC {mark}", f"pc{mark}@{school.slug}.test", User.Role.PARENT)
            )
            ParentLink.objects.get_or_create(school=school, parent=parent, student=student)
            return ConsentRecord.objects.create(
                school=school,
                parent=parent,
                student=student,
                notice=notice,
                purpose=ConsentPurpose.CORE_SCHOOL_SERVICE,
                decision=ConsentRecord.Decision.GRANTED,
                source_ip_masked="127.0.0.0",
            )

        def data_export_job_row(school, mark):
            from school.models import DataExportJob

            actor = self.admin if school == self.school else admin_b
            return DataExportJob.objects.create(
                school=school,
                requested_by=actor,
                request_reference=f"REF-{mark}",
                status=DataExportJob.Status.PENDING,
                token=f"export-tok-{school.pk}-{mark}",
                expires_at=timezone.now() + timedelta(hours=1),
            )

        def child_deletion_hold_row(school, mark):
            from school.models import ChildDeletionHold

            actor = self.admin if school == self.school else admin_b
            student = Student.objects.filter(school=school).first() or student_row(school, mark)
            return ChildDeletionHold.objects.create(
                school=school,
                student=student,
                requested_by=actor,
                request_reference=f"CH-{mark}",
                hold_until=timezone.now() + timedelta(days=30),
            )

        def school_deletion_hold_row(school, mark):
            from school.models import SchoolDeletionHold

            actor = self.admin if school == self.school else admin_b
            return SchoolDeletionHold.objects.create(
                school=school,
                requested_by=actor,
                request_reference=f"SH-{mark}",
                hold_until=timezone.now() + timedelta(days=30),
                checklist={"backups_noted": True},
            )

        builders = [
            settings_row,
            teacher_row,
            section_row,
            student_row,
            attendance_row,
            mark_row,
            parent_row,
            payment_row,
            work_row,
            audit_row,
            calendar_row,
            school_audit_row,
            period_row,
            subject_row,
            teacher_subject_row,
            timetable_slot_row,
            substitution_row,
            exam_row,
            exam_subject_row,
            marks_sheet_row,
            mark_entry_row,
            grade_scale_row,
            grade_band_row,
            report_card_row,
            co_scholastic_row,
            release_schedule_row,
            student_section_history_row,
            bulk_import_batch_row,
            credentials_sheet_row,
            announcement_row,
            announcement_target_row,
            announcement_read_row,
            leave_request_row,
            notification_row,
            notification_delivery_row,
            notification_preference_row,
            notification_email_cap_counter_row,
            ai_usage_row,
            privacy_notice_row,
            consent_record_row,
            data_export_job_row,
            child_deletion_hold_row,
            school_deletion_hold_row,
        ]
        seen = set()
        for build in builders:
            left, right = self._pair(build)
            seen.add(type(left))
            with tenant_context(self.school):
                ids = set(type(left).objects.values_list("pk", flat=True))
            self.assertIn(left.pk, ids)
            self.assertNotIn(right.pk, ids)
            with tenant_context(None):
                with self.assertRaises(TenantNotSet):
                    type(left).objects.all()
        subclasses = {model for model in TenantModel.__subclasses__() if not model._meta.abstract}
        self.assertEqual(seen, subclasses)


class HostTests(PhaseCase):
    def test_unknown_subdomain_is_not_found(self):
        client = Client(HTTP_HOST="missing.localhost")
        self.assertEqual(client.get("/").status_code, 404)

    def test_school_user_on_the_other_host_is_denied(self):
        self.client.defaults["HTTP_HOST"] = "lakeview.localhost"
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 403)

    def test_detail_pages_hide_the_other_schools_ids(self):
        with tenant_context(self.other):
            teacher = make_teacher(self.other, "Other", "other-teacher@lakeview.test", "T-8")
            section = make_section(self.other, "5", "B", teacher)
            student = make_student(self.other, section, "Other Child", "LA-9")
            parent = make_user(self.other, "Other Parent", "op@lakeview.test", User.Role.PARENT)
            ParentLink.objects.create(school=self.other, parent=parent, student=student)
            owner = teacher.user
            item = create_item(
                actor=owner,
                owner=owner,
                school=self.other,
                kind=WorkItem.Kind.MARKS,
                title="Other marks",
            )
        targets = [
            reverse("student_edit", args=[student.pk]),
            reverse("teacher_edit", args=[teacher.pk]),
            reverse("section_edit", args=[section.pk]),
            reverse("parent_edit", args=[parent.pk]),
            reverse("attendance_section", args=[section.pk]),
            reverse("workflow_item", args=[item.pk]),
        ]
        self.client.defaults["HTTP_HOST"] = "sunrise.localhost"
        for url in targets:
            status = self.client.get(url).status_code
            # Workflow sandbox is DEBUG/platform only; cross-school still never exposes the row.
            if "workflow" in url:
                self.assertIn(status, (403, 404), url)
            else:
                self.assertEqual(status, 404, url)


class LoginTests(PhaseCase):
    def test_the_same_username_logs_into_the_school_on_the_host(self):
        with tenant_context(self.other):
            make_user(self.other, "Kiran Desai", "kiran@lakeview.test", User.Role.ADMIN, "A184220")
        sunrise = Client(HTTP_HOST="sunrise.localhost")
        lakeview = Client(HTTP_HOST="lakeview.localhost")
        sunrise.post(reverse("login"), {"username": "A184220", "password": PASSWORD})
        lakeview.post(reverse("login"), {"username": "A184220", "password": PASSWORD})
        self.assertContains(sunrise.get(reverse("home")), "Aditi")
        self.assertContains(lakeview.get(reverse("home")), "Kiran")

    def test_a_username_cannot_repeat_inside_one_school(self):
        with tenant_context(self.school):
            taken = "T111111"
            make_user(self.school, "Second", "second@sunrise.test", User.Role.TEACHER, taken)
            calls = {"n": 0}

            def choice(alphabet):
                if alphabet != "0123456789":
                    return "a"
                calls["n"] += 1
                return "1" if calls["n"] <= 6 else "2"

            with patch("school.accounts.secrets.choice", side_effect=choice):
                fresh = generate_username(self.school, User.Role.TEACHER)
        self.assertNotEqual(fresh, taken)

    def test_unknown_username_and_wrong_password_look_the_same(self):
        client = Client(HTTP_HOST="sunrise.localhost")
        unknown = client.post(reverse("login"), {"username": "Z999999", "password": "not-the-pass"})
        wrong = client.post(reverse("login"), {"username": "A184220", "password": "not-the-pass"})
        self.assertEqual(unknown.status_code, wrong.status_code)
        self.assertEqual(_without_csrf(unknown.content), _without_csrf(wrong.content))
        self.assertContains(wrong, "That username or password is not right. Try again.")

    def test_lockout_is_scoped_to_the_school_username_and_ip_and_then_clears(self):
        with tenant_context(self.other):
            make_user(self.other, "Kiran Desai", "kiran@lakeview.test", User.Role.ADMIN, "A184220")
        clock = {"now": timezone.now()}

        def frozen():
            return clock["now"]

        make_user(self.school, "Lock Target", "lock@sunrise.test", User.Role.TEACHER, "T000777")
        sunrise = Client(HTTP_HOST="sunrise.localhost")
        lakeview = Client(HTTP_HOST="lakeview.localhost")
        with patch("axes.handlers.proxy.now", side_effect=frozen):
            codes = []
            for _ in range(5):
                failed = sunrise.post(reverse("login"), {"username": "T000777", "password": "wrong-pass-1"})
                codes.append(failed.status_code)
            self.assertEqual(codes[:4], [200, 200, 200, 200])
            self.assertEqual(codes[4], 429)
            locked = sunrise.post(reverse("login"), {"username": "T000777", "password": PASSWORD})
            self.assertEqual(locked.status_code, 429)
            other = lakeview.post(reverse("login"), {"username": "A184220", "password": PASSWORD})
            self.assertEqual(other.status_code, 302)
            clock["now"] = clock["now"] + timedelta(minutes=16)
            opened = sunrise.post(reverse("login"), {"username": "T000777", "password": PASSWORD})
            self.assertEqual(opened.status_code, 302)
        self.assertTrue(
            SecurityEvent.unscoped.filter(school=self.school, action=SecurityEvent.Action.LOCKOUT).exists()
        )


class PasswordTests(PhaseCase):
    def test_must_change_password_blocks_the_rest_of_the_app(self):
        self.teacher.must_change_password = True
        self.teacher.save(update_fields=["must_change_password"])
        self.client.force_login(self.teacher)
        self.assertRedirects(self.client.get(reverse("home")), reverse("password_change"))
        response = self.client.post(
            reverse("password_change"),
            {
                "old_password": PASSWORD,
                "new_password1": NEW_PASSWORD,
                "new_password2": NEW_PASSWORD,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.teacher.refresh_from_db()
        self.assertFalse(self.teacher.must_change_password)
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)

    def test_a_temporary_password_is_not_stored_or_audited(self):
        from karobapaar.platform.services import reset_password

        actor, _device = platform_user("super", User.Role.PLATFORM_SUPERUSER, can_pay=True)
        password = reset_password(actor=actor, user=self.teacher, source="api", token_id=4)
        self.teacher.refresh_from_db()
        self.assertNotIn(password, self.teacher.password)
        self.assertTrue(self.teacher.must_change_password)
        for event in SecurityEvent.unscoped.all():
            self.assertNotIn(password, f"{event.note} {event.username} {event.action}")
        for event in PlatformAuditEvent.objects.all():
            self.assertNotIn(password, json.dumps(event.payload))
        self.assertNotIn(password, self.teacher.password)

    def test_school_admin_resets_a_teacher_and_not_another_admin_or_another_school(self):
        before = SecurityEvent.unscoped.filter(action=SecurityEvent.Action.PASSWORD_RESET).count()
        response = self.client.post(reverse("school_user_reset", args=[self.teacher.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Copy this now")
        self.assertEqual(
            SecurityEvent.unscoped.filter(action=SecurityEvent.Action.PASSWORD_RESET).count(),
            before + 1,
        )
        other_admin = make_user(self.school, "Second Admin", "second@sunrise.test", User.Role.ADMIN, "A999111")
        self.assertEqual(self.client.post(reverse("school_user_reset", args=[other_admin.pk])).status_code, 403)
        staff, _device = platform_user("support", User.Role.PLATFORM_SUPPORT)
        self.assertEqual(self.client.post(reverse("school_user_reset", args=[staff.pk])).status_code, 404)
        with tenant_context(self.other):
            foreign = make_user(self.other, "Foreign", "foreign@lakeview.test", User.Role.TEACHER, "T555000")
        self.assertEqual(self.client.post(reverse("school_user_reset", args=[foreign.pk])).status_code, 404)
        parent = make_user(self.school, "Meera", "meera@sunrise.test", User.Role.PARENT, "P184220")
        parent_reset = self.client.post(reverse("school_user_reset", args=[parent.pk]))
        self.assertEqual(parent_reset.status_code, 200)
        self.assertEqual(
            SecurityEvent.unscoped.filter(action=SecurityEvent.Action.PASSWORD_RESET).count(),
            before + 2,
        )


class SubscriptionTests(PhaseCase):
    def test_states_and_paid_until_arithmetic(self):
        today = timezone.localdate()
        self.school.paid_until = today + timedelta(days=40)
        self.school.status = School.Status.ACTIVE
        self.school.save()
        self.assertEqual(self.school.access_state(today), School.Access.FULL)
        early = self.school.extend_paid_until(2, today)
        self.assertEqual(early, __import__("school.models", fromlist=["add_months"]).add_months(today + timedelta(days=40), 2))

        self.school.paid_until = today - timedelta(days=3)
        self.school.grace_days = 14
        self.school.save()
        self.assertEqual(self.school.access_state(today), School.Access.READ_ONLY)
        late = self.school.extend_paid_until(1, today)
        self.assertEqual(late, __import__("school.models", fromlist=["add_months"]).add_months(today, 1))

        self.assertEqual(self.client.get(reverse("students")).status_code, 200)
        blocked_write = self.client.post(reverse("student_create"), {})
        self.assertEqual(blocked_write.status_code, 403)
        self.assertContains(blocked_write, "grace period", status_code=403)
        with self.assertRaises(WorkflowError):
            submit(
                create_item(
                    actor=self.teacher,
                    owner=self.teacher,
                    school=self.school,
                    kind=WorkItem.Kind.MARKS,
                    title="Should fail",
                ),
                self.teacher,
            )

        self.school.paid_until = today - timedelta(days=30)
        self.school.save()
        self.assertEqual(self.school.access_state(today), School.Access.BLOCKED)
        ended = self.client.get(reverse("home"))
        self.assertContains(ended, "Subscription ended, contact your school admin", status_code=403)

        self.school.paid_until = today + timedelta(days=10)
        self.school.status = School.Status.SUSPENDED
        self.school.save()
        self.assertEqual(self.school.access_state(today), School.Access.BLOCKED)

        actor, _device = platform_user("payer", User.Role.PLATFORM_SUPERUSER)
        self.school.status = School.Status.ACTIVE
        self.school.paid_until = today - timedelta(days=20)
        self.school.save()
        mark_paid(actor=actor, school=self.school, amount="500.00", reference="CHQ-1", months=3, source="panel")
        self.school.refresh_from_db()
        self.assertEqual(self.school.status, School.Status.ACTIVE)
        self.assertEqual(self.school.access_state(today), School.Access.FULL)
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)


class PlatformTests(PhaseCase):
    def setUp(self):
        super().setUp()
        self.superuser, self.super_device = platform_user("super", User.Role.PLATFORM_SUPERUSER)
        self.support, self.support_device = platform_user("support", User.Role.PLATFORM_SUPPORT)
        self.panel = Client(HTTP_HOST="admin.localhost")

    @override_settings(REQUIRE_OTP=True)
    def test_two_factor_is_required_and_support_cannot_record_a_payment(self):
        self.panel.force_login(self.superuser)
        self.assertRedirects(self.panel.get(reverse("platform_schools")), reverse("platform_otp"))
        self.assertEqual(ApiToken.objects.count(), 0)
        self.panel.post(reverse("platform_tokens"), {"name": "early"})
        self.assertEqual(ApiToken.objects.count(), 0)
        confirm_otp(self.panel, self.super_device)
        self.assertEqual(self.panel.get(reverse("platform_schools")).status_code, 200)
        created = self.panel.post(reverse("platform_tokens"), {"name": "Postman"})
        self.assertEqual(created.status_code, 200)
        self.assertEqual(ApiToken.objects.filter(user=self.superuser).count(), 1)
        self.assertNotIn(ApiToken.objects.get().token_hash, created.content.decode())

        self.panel.force_login(self.support)
        confirm_otp(self.panel, self.support_device)
        denied = self.panel.post(
            reverse("platform_school_pay", args=[self.school.pk]),
            {"amount": "10.00", "reference": "nope", "months": 1},
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(SubscriptionPayment.unscoped.count(), 0)

        teacher_client = Client(HTTP_HOST="admin.localhost")
        teacher_client.force_login(self.teacher)
        self.assertEqual(teacher_client.get(reverse("platform_schools")).status_code, 403)
        api = APIClient(HTTP_HOST="admin.localhost")
        self.assertIn(api.get("/api/platform/v1/schools/").status_code, (401, 403))


class ApiTests(PhaseCase):
    def setUp(self):
        super().setUp()
        self.superuser, self.device = platform_user("super", User.Role.PLATFORM_SUPERUSER)
        self.panel = Client(HTTP_HOST="admin.localhost")
        self.panel.force_login(self.superuser)
        confirm_otp(self.panel, self.device)
        self.superuser.is_verified = lambda: True
        _token, self.raw = create_api_token(actor=self.superuser, name="Postman")
        self.api = APIClient(HTTP_HOST="admin.localhost")
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {self.raw}")

    def test_tokens_and_hosts(self):
        self.assertEqual(self.api.get("/api/platform/v1/schools/").status_code, 200)
        stored = ApiToken.objects.get()
        self.assertNotEqual(stored.token_hash, self.raw)
        self.assertEqual(len(stored.token_hash), 64)
        missing = APIClient(HTTP_HOST="admin.localhost")
        self.assertIn(missing.get("/api/platform/v1/schools/").status_code, (401, 403))
        stored.revoked_at = timezone.now()
        stored.save(update_fields=["revoked_at"])
        self.assertEqual(self.api.get("/api/platform/v1/schools/").status_code, 401)
        stored.revoked_at = None
        stored.expires_at = timezone.now() - timedelta(minutes=1)
        stored.save(update_fields=["revoked_at", "expires_at"])
        self.assertEqual(self.api.get("/api/platform/v1/schools/").status_code, 401)
        stored.expires_at = timezone.now() + timedelta(days=1)
        stored.save(update_fields=["expires_at"])
        school_host = APIClient(HTTP_HOST="sunrise.localhost")
        school_host.credentials(HTTP_AUTHORIZATION=f"Bearer {self.raw}")
        self.assertEqual(school_host.get("/api/platform/v1/schools/").status_code, 404)

    def test_changes_are_audited_and_match_the_panel(self):
        before = PlatformAuditEvent.objects.count()
        created = self.api.post(
            "/api/platform/v1/schools/",
            {"name": "North Ridge School", "slug": "north-ridge"},
            format="json",
        )
        self.assertNotIn("suspend_school", "used")
        self.assertEqual(created.status_code, 201)
        self.assertGreater(PlatformAuditEvent.objects.count(), before)
        self.assertNotIn(created.data["admin"]["password"], json.dumps(PlatformAuditEvent.objects.latest("pk").payload))
        panel_school = open_school("Panel School", "panel-school")
        api_school = open_school("API School", "api-school")
        for name, status, _service in (
            ("suspend", School.Status.SUSPENDED, "suspend"),
            ("reactivate", School.Status.ACTIVE, "reactivate"),
        ):
            with self.subTest(action=name):
                if name == "reactivate":
                    panel_school.status = School.Status.SUSPENDED
                    api_school.status = School.Status.SUSPENDED
                    panel_school.save(update_fields=["status"])
                    api_school.save(update_fields=["status"])
                self.panel.post(reverse(f"platform_school_{name}", args=[panel_school.pk]))
                self.api.post(f"/api/platform/v1/schools/{api_school.pk}/{name}/")
                panel_school.refresh_from_db()
                api_school.refresh_from_db()
                self.assertEqual(panel_school.status, status)
                self.assertEqual(api_school.status, api_school.status)
                self.assertEqual(panel_school.status, api_school.status)
        paid_before = timezone.localdate() + timedelta(days=10)
        for school in (panel_school, api_school):
            school.status = School.Status.ACTIVE
            school.paid_until = paid_before
            school.save(update_fields=["status", "paid_until"])
        self.panel.post(
            reverse("platform_school_pay", args=[panel_school.pk]),
            {"amount": "250.00", "reference": "CASH", "months": 2},
        )
        self.api.post(
            f"/api/platform/v1/schools/{api_school.pk}/mark-paid/",
            {"amount": "250.00", "reference": "CASH", "months": 2},
            format="json",
        )
        panel_school.refresh_from_db()
        api_school.refresh_from_db()
        self.assertEqual(panel_school.paid_until, api_school.paid_until)
        self.assertEqual(panel_school.status, School.Status.ACTIVE)
        self.assertTrue(PlatformAuditEvent.objects.filter(action="payment_recorded", source="api").exists())
        self.assertTrue(PlatformAuditEvent.objects.filter(action="payment_recorded", source="panel").exists())

    @override_settings(
        REST_FRAMEWORK={
            "DEFAULT_THROTTLE_RATES": {"platform": "2/min", "platform_sensitive": "10/min"},
            "EXCEPTION_HANDLER": "karobapaar.platform.exceptions.platform_exception_handler",
            "DEFAULT_AUTHENTICATION_CLASSES": ["karobapaar.platform.authentication.BearerTokenAuthentication"],
            "DEFAULT_PERMISSION_CLASSES": ["karobapaar.platform.permissions.IsPlatformUser"],
        }
    )
    def test_throttling_returns_429(self):
        from django.core.cache import cache

        from karobapaar.platform.throttling import PlatformThrottle

        cache.clear()
        with patch.object(PlatformThrottle, "get_rate", return_value="2/min"):
            responses = [self.api.get("/api/platform/v1/schools/") for _ in range(3)]
        self.assertEqual(responses[-1].status_code, 429)
        self.assertIn("Too many requests", responses[-1].content.decode())
