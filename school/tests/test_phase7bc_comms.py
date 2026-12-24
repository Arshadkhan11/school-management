"""Phase 7b announcements and 7c leave requests."""

import io
import threading
from datetime import datetime, time, timedelta
from unittest import skipUnless

from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from school.announcements import (
    AnnouncementError,
    create_announcement,
    store_attachment,
    visible_announcements_for,
    withdraw_announcement,
)
from school.attendance import live_version
from school.attendance_report import PERCENT_NOTE, build_monthly_report
from school.leave import (
    LeaveError,
    approve_leave,
    cancel_leave,
    reject_leave,
    submit_student_leave,
    submit_teacher_leave,
)
from school.models import (
    Announcement,
    AnnouncementRead,
    AttendanceMark,
    LeaveRequest,
    ParentLink,
    School,
    SchoolAuditEvent,
    SchoolSettings,
    User,
)
from school.tests.threads import closes_connection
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
from workflow.services import edit_attendance_marks, submit


def at_on(day, hour=10):
    moment = datetime(day.year, day.month, day.day, hour, 0, 0)
    return timezone.make_aware(moment, timezone.get_current_timezone())


@override_settings(TIME_ZONE="Asia/Kolkata")
class Phase7bcBase(TestCase):
    def setUp(self):
        cache.clear()
        self.school = open_school()
        self._tenant = tenant_context(self.school)
        self._tenant.__enter__()
        self.addCleanup(self._tenant.__exit__, None, None, None)
        self.client.defaults["HTTP_HOST"] = "sample.localhost"
        SchoolSettings.objects.create(
            school=self.school,
            attendance_edit_cutoff=time(11, 0),
            leave_past_days_window=7,
        )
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
        self.kabir = make_student(self.school, self.other_section, "Kabir Malhotra", "SS-3", "1")
        self.parent = make_user(self.school, "Meera Kulkarni", "meera@sampleschool.edu.in", User.Role.PARENT)
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.aisha)
        self.other_parent = make_user(
            self.school, "Rahul Malhotra", "rahul@sampleschool.edu.in", User.Role.PARENT
        )
        ParentLink.objects.create(school=self.school, parent=self.other_parent, student=self.kabir)
        self.today = timezone.localdate()


class AnnouncementAudienceTests(Phase7bcBase):
    def test_parent_never_sees_other_section_announcement(self):
        create_announcement(
            actor=self.admin,
            school=self.school,
            title="6B only",
            body="Hello 6B",
            audience=Announcement.Audience.SECTIONS,
            section_ids=[self.other_section.pk],
            publish_now=True,
        )
        create_announcement(
            actor=self.admin,
            school=self.school,
            title="Whole school",
            body="Everyone",
            audience=Announcement.Audience.SCHOOL,
            publish_now=True,
        )
        mine = list(visible_announcements_for(self.parent))
        titles = [a.title for a in mine]
        self.assertIn("Whole school", titles)
        self.assertNotIn("6B only", titles)

        self.client.force_login(self.parent)
        page = self.client.get(reverse("announcements"))
        self.assertContains(page, "Whole school")
        self.assertNotContains(page, "6B only")

    def test_unpublished_expired_withdrawn_hidden(self):
        draft = create_announcement(
            actor=self.admin,
            school=self.school,
            title="Draft",
            body="Secret",
            audience=Announcement.Audience.SCHOOL,
            publish_now=False,
        )
        future = create_announcement(
            actor=self.admin,
            school=self.school,
            title="Future",
            body="Later",
            audience=Announcement.Audience.SCHOOL,
            publish_at=timezone.now() + timedelta(days=2),
            publish_now=False,
        )
        expired = create_announcement(
            actor=self.admin,
            school=self.school,
            title="Expired",
            body="Old",
            audience=Announcement.Audience.SCHOOL,
            publish_now=True,
        )
        Announcement.objects.filter(pk=expired.pk).update(
            status=Announcement.Status.PUBLISHED,
            publish_at=timezone.now() - timedelta(days=2),
            expires_at=timezone.now() - timedelta(hours=1),
        )
        live = create_announcement(
            actor=self.admin,
            school=self.school,
            title="Live",
            body="Now",
            audience=Announcement.Audience.SCHOOL,
            publish_now=True,
        )
        withdraw_announcement(self.admin, live)
        titles = [a.title for a in visible_announcements_for(self.parent)]
        self.assertEqual(titles, [])
        self.assertFalse(draft.is_visible_now())
        self.assertFalse(future.is_visible_now())

    def test_teacher_cannot_post(self):
        self.client.force_login(self.teacher.user)
        resp = self.client.get(reverse("announcement_create"))
        self.assertEqual(resp.status_code, 403)

    def test_mark_read_and_unread_marker(self):
        a = create_announcement(
            actor=self.admin,
            school=self.school,
            title="Notice",
            body="Read me",
            audience=Announcement.Audience.SCHOOL,
            publish_now=True,
        )
        self.client.force_login(self.parent)
        inbox = self.client.get(reverse("announcements"))
        self.assertContains(inbox, "Unread")
        self.client.get(reverse("announcement_detail", args=[a.pk]))
        self.assertTrue(AnnouncementRead.objects.filter(announcement=a, user=self.parent).exists())
        inbox2 = self.client.get(reverse("announcements"))
        self.assertNotContains(inbox2, "Unread")


class AnnouncementAttachmentTests(Phase7bcBase):
    def test_attachment_type_and_size(self):
        with self.assertRaises(AnnouncementError):
            store_attachment(SimpleUploadedFile("x.exe", b"MZ\x00\x00", content_type="application/octet-stream"))
        huge = SimpleUploadedFile("big.pdf", b"%PDF" + b"x" * (5 * 1024 * 1024 + 10), content_type="application/pdf")
        with self.assertRaises(AnnouncementError):
            store_attachment(huge)
        ok = store_attachment(
            SimpleUploadedFile("note.pdf", b"%PDF-1.4 hello", content_type="application/pdf")
        )
        self.assertEqual(ok["attachment_content_type"], "application/pdf")

    def test_attachment_acl_no_direct_media(self):
        a = create_announcement(
            actor=self.admin,
            school=self.school,
            title="With file",
            body="See attach",
            audience=Announcement.Audience.SECTIONS,
            section_ids=[self.section.pk],
            publish_now=True,
            attachment=SimpleUploadedFile("note.pdf", b"%PDF-1.4 hello", content_type="application/pdf"),
        )
        # Other section parent cannot download.
        self.client.force_login(self.other_parent)
        denied = self.client.get(reverse("announcement_attachment", args=[a.pk]))
        self.assertEqual(denied.status_code, 404)
        # Addressed parent can.
        self.client.force_login(self.parent)
        ok = self.client.get(reverse("announcement_attachment", args=[a.pk]))
        self.assertEqual(ok.status_code, 200)
        # Direct media URL is not routed.
        if a.attachment_path:
            bare = self.client.get("/media/" + a.attachment_path)
            self.assertIn(bare.status_code, (404, 301, 302))


class LeaveFlowTests(Phase7bcBase):
    def _submit_live_register(self, aisha="present", vihaan="present"):
        from school.attendance import ensure_register

        item = ensure_register(self.teacher.user, self.section, self.today)
        statuses = {self.aisha.pk: aisha, self.vihaan.pk: vihaan}
        current = {
            m.student_id: m.status for m in AttendanceMark.objects.filter(work_item=item)
        }
        if current != statuses:
            edit_attendance_marks(item, self.teacher.user, statuses)
        return submit(item, self.teacher.user)

    def test_overlap_refused(self):
        leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=self.today,
            to_date=self.today,
            reason="Fever",
        )
        with self.assertRaises(LeaveError):
            submit_student_leave(
                actor=self.parent,
                student=self.aisha,
                from_date=self.today,
                to_date=self.today + timedelta(days=1),
                reason="Still sick",
            )
        self.assertEqual(leave.status, LeaveRequest.Status.SUBMITTED)

    def test_maker_checker_parent_teacher_cannot_self_approve(self):
        # Teacher who is also linked as parent of aisha.
        ParentLink.objects.create(school=self.school, parent=self.teacher.user, student=self.aisha)
        leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=self.today,
            to_date=self.today,
            reason="Trip",
        )
        with self.assertRaises(LeaveError):
            approve_leave(self.teacher.user, leave)

    def test_approval_creates_attendance_revision_and_reject_reverses(self):
        live = self._submit_live_register(aisha="present", vihaan="present")
        leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=self.today,
            to_date=self.today,
            reason="Clinic",
        )
        approve_leave(self.teacher.user, leave)
        leave.refresh_from_db()
        self.assertEqual(leave.status, LeaveRequest.Status.APPROVED)
        new_live = live_version(self.section, self.today)
        self.assertNotEqual(new_live.pk, live.pk)
        self.assertEqual(new_live.supersedes_id, live.pk)
        mark = AttendanceMark.objects.get(work_item=new_live, student=self.aisha)
        self.assertEqual(mark.status, AttendanceMark.Status.ON_LEAVE)
        self.assertTrue(
            SchoolAuditEvent.objects.filter(
                action=SchoolAuditEvent.Action.LEAVE_APPROVE, school=self.school
            ).exists()
        )
        reject_leave(self.coordinator, leave, decision_reason="Mistake")
        leave.refresh_from_db()
        self.assertEqual(leave.status, LeaveRequest.Status.REJECTED)
        restored = live_version(self.section, self.today)
        mark2 = AttendanceMark.objects.get(work_item=restored, student=self.aisha)
        self.assertEqual(mark2.status, AttendanceMark.Status.PRESENT)

    def test_percentage_formula_with_leave(self):
        self._submit_live_register(aisha="on_leave", vihaan="present")
        report = build_monthly_report(self.section, self.today.year, self.today.month)
        self.assertEqual(report["percent_note"], PERCENT_NOTE)
        aisha_row = next(r for r in report["rows"] if r["student"].pk == self.aisha.pk)
        # Denominator excludes on_leave days.
        self.assertEqual(aisha_row["on_leave"], 1)
        self.assertEqual(aisha_row["effective_days"], aisha_row["working_days"] - 1)

    def test_non_working_day_refused(self):
        # Sunday weekly off by default.
        sunday = self.today + timedelta(days=(6 - self.today.weekday()) % 7)
        if sunday == self.today and self.today.weekday() != 6:
            sunday = self.today + timedelta(days=7)
        # Force a pure Sunday range with no working days.
        from school.calendar import is_working_day

        day = self.today
        for _ in range(14):
            if not is_working_day(self.school, day):
                with self.assertRaises(LeaveError):
                    submit_student_leave(
                        actor=self.parent,
                        student=self.aisha,
                        from_date=day,
                        to_date=day,
                        reason="Off day",
                    )
                break
            day += timedelta(days=1)

    def test_parent_only_own_children_and_cancel(self):
        leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=self.today,
            to_date=self.today,
            reason="Family",
        )
        with self.assertRaises(Exception):
            submit_student_leave(
                actor=self.parent,
                student=self.kabir,
                from_date=self.today,
                to_date=self.today,
                reason="Nope",
            )
        cancel_leave(self.parent, leave)
        leave.refresh_from_db()
        self.assertEqual(leave.status, LeaveRequest.Status.CANCELLED)

    def test_teacher_leave_coordinator_approves(self):
        leave = submit_teacher_leave(
            actor=self.teacher.user,
            from_date=self.today,
            to_date=self.today,
            reason="Personal",
        )
        with self.assertRaises(Exception):
            approve_leave(self.teacher.user, leave)
        approve_leave(self.coordinator, leave)
        leave.refresh_from_db()
        self.assertEqual(leave.status, LeaveRequest.Status.APPROVED)

    def test_read_only_school_refused(self):
        self.school.status = School.Status.ACTIVE
        self.school.paid_until = timezone.localdate() - timedelta(days=1)
        self.school.grace_days = 14
        self.school.save()
        self.assertEqual(self.school.access_state(), School.Access.READ_ONLY)
        with self.assertRaises(Exception):
            create_announcement(
                actor=self.admin,
                school=self.school,
                title="Nope",
                body="Blocked",
                audience=Announcement.Audience.SCHOOL,
                publish_now=True,
            )
        with self.assertRaises(Exception):
            submit_student_leave(
                actor=self.parent,
                student=self.aisha,
                from_date=self.today,
                to_date=self.today,
                reason="Nope",
            )

    def test_role_access_screens(self):
        self.client.force_login(self.parent)
        self.assertEqual(self.client.get(reverse("leave")).status_code, 200)
        self.assertEqual(self.client.get(reverse("leave_apply_student")).status_code, 200)
        self.client.force_login(self.teacher.user)
        self.assertEqual(self.client.get(reverse("leave")).status_code, 200)
        self.client.force_login(self.coordinator)
        self.assertEqual(self.client.get(reverse("announcements")).status_code, 200)
        self.assertEqual(self.client.get(reverse("announcement_create")).status_code, 200)

    def test_tenant_isolation(self):
        other = open_school("other", "other")
        with tenant_context(other):
            SchoolSettings.objects.create(school=other, attendance_edit_cutoff=time(11, 0))
            admin2 = make_user(other, "Other Admin", "oa@other.edu.in", User.Role.ADMIN)
            create_announcement(
                actor=admin2,
                school=other,
                title="Other school",
                body="Secret",
                audience=Announcement.Audience.SCHOOL,
                publish_now=True,
            )
        titles = [a.title for a in visible_announcements_for(self.parent)]
        self.assertNotIn("Other school", titles)
        self.assertEqual(Announcement.objects.filter(school=self.school, title="Other school").count(), 0)


@skipUnless(connection.vendor == "postgresql", "Needs Postgres row locks")
class LeaveConcurrentApproveTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.school = open_school()
        with tenant_context(self.school):
            SchoolSettings.objects.create(school=self.school, attendance_edit_cutoff=time(11, 0))
            self.admin = make_user(self.school, "Aditi", "aditi@s.edu", User.Role.ADMIN)
            self.coordinator = make_user(self.school, "Neha", "neha@s.edu", User.Role.COORDINATOR)
            self.teacher = make_teacher(self.school, "Ananya", "ananya@s.edu", "T-1")
            self.section = make_section(self.school, "6", "A", self.teacher)
            self.aisha = make_student(self.school, self.section, "Aisha", "SS-1", "1")
            self.parent = make_user(self.school, "Meera", "meera@s.edu", User.Role.PARENT)
            ParentLink.objects.create(school=self.school, parent=self.parent, student=self.aisha)
            today = timezone.localdate()
            self.leave_id = submit_student_leave(
                actor=self.parent,
                student=self.aisha,
                from_date=today,
                to_date=today,
                reason="Concurrent",
            ).pk

    def test_concurrent_approve_one_decision(self):
        results = []
        errors = []

        @closes_connection
        def worker(actor_id):
            try:
                with tenant_context(self.school):
                    actor = User.objects.get(pk=actor_id)
                    leave = LeaveRequest.objects.get(pk=self.leave_id)
                    approve_leave(actor, leave)
                    results.append(actor_id)
            except Exception as exc:  # noqa: BLE001 — collect for assertion
                errors.append(str(exc))

        t1 = threading.Thread(target=worker, args=(self.teacher.user_id,))
        t2 = threading.Thread(target=worker, args=(self.coordinator.pk,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        with tenant_context(self.school):
            leave = LeaveRequest.objects.get(pk=self.leave_id)
            self.assertEqual(leave.status, LeaveRequest.Status.APPROVED)
            self.assertEqual(
                SchoolAuditEvent.objects.filter(
                    action=SchoolAuditEvent.Action.LEAVE_APPROVE, school=self.school
                ).count(),
                1,
            )
        self.assertEqual(len(results), 1)
        self.assertTrue(errors)


class SupportCommsApiTests(Phase7bcBase):
    def setUp(self):
        super().setUp()
        from karobapaar.platform.models import ApiToken
        from rest_framework.test import APIClient
        from school.tests.test_phase2b import platform_user

        self.support, _device = platform_user("sup7bc", User.Role.PLATFORM_SUPPORT)
        raw = "phase7bc-support-token-test-only"
        ApiToken.objects.create(
            user=self.support,
            name="Phase7bc",
            token_hash=ApiToken.hash_raw(raw),
            expires_at=timezone.now() + timedelta(days=1),
        )
        self.raw = raw
        self.api = APIClient(HTTP_HOST="admin.localhost")
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {self.raw}")

    def test_support_leave_and_announcements(self):
        create_announcement(
            actor=self.admin,
            school=self.school,
            title="API notice",
            body="Body",
            audience=Announcement.Audience.SCHOOL,
            publish_now=True,
        )
        submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=self.today,
            to_date=self.today,
            reason="API leave",
        )
        ann = self.api.get(f"/api/support/v1/announcements/?school={self.school.slug}")
        self.assertEqual(ann.status_code, 200)
        self.assertGreaterEqual(len(ann.json()["announcements"]), 1)
        leave = self.api.get(f"/api/support/v1/leave/?school={self.school.slug}")
        self.assertEqual(leave.status_code, 200)
        self.assertGreaterEqual(len(leave.json()["leave_requests"]), 1)
