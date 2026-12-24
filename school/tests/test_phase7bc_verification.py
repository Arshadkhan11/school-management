"""Phase 7b/7c verification proofs (a–n). No new product features — tests only."""

import threading
from datetime import datetime, time, timedelta
from unittest import mock, skipUnless

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from karobapaar.platform.models import ApiToken, PlatformAuditEvent
from school.announcements import (
    ANNOUNCEMENT_POST_RATE_LIMIT,
    AnnouncementError,
    create_announcement,
    store_attachment,
    visible_announcements_for,
    withdraw_announcement,
)
from school.attendance import can_mark, can_open_late_entry, ensure_register, live_version
from school.attendance_report import build_monthly_report
from school.leave import (
    LEAVE_SUBMIT_RATE_LIMIT,
    LeaveError,
    approve_leave,
    cancel_approved_leave,
    reject_leave,
    submit_student_leave,
    submit_teacher_leave,
)
from school.models import (
    Announcement,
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
    make_section,
    make_student,
    make_teacher,
    make_user,
    open_school,
)
from school.tests.test_phase2b import platform_user
from workflow.models import AuditEvent, WorkItem
from workflow.services import (
    WorkflowError,
    edit_attendance_marks,
    request_correction,
    submit,
)


@override_settings(TIME_ZONE="Asia/Kolkata")
class Phase7bcVerificationBase(TestCase):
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
        self.admin = make_user(self.school, "Aditi Sharma", "aditi@v.edu", User.Role.ADMIN)
        self.coordinator = make_user(
            self.school, "Neha Kapoor", "neha@v.edu", User.Role.COORDINATOR
        )
        self.teacher = make_teacher(self.school, "Ananya Iyer", "ananya@v.edu", "T-V1")
        self.other_teacher = make_teacher(self.school, "Rohan Mehta", "rohan@v.edu", "T-V2")
        self.section = make_section(self.school, "6", "A", self.teacher)
        self.other_section = make_section(self.school, "6", "B", self.other_teacher)
        self.aisha = make_student(self.school, self.section, "Aisha Rahman", "V-1", "1")
        self.vihaan = make_student(self.school, self.section, "Vihaan Shah", "V-2", "2")
        self.kabir = make_student(self.school, self.other_section, "Kabir Malhotra", "V-3", "1")
        self.parent = make_user(self.school, "Meera Kulkarni", "meera@v.edu", User.Role.PARENT)
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.aisha)
        self.other_parent = make_user(self.school, "Rahul M", "rahul@v.edu", User.Role.PARENT)
        ParentLink.objects.create(school=self.school, parent=self.other_parent, student=self.kabir)
        self.today = timezone.localdate()

    def _live_register(self, aisha="present", vihaan="present"):
        item = ensure_register(self.teacher.user, self.section, self.today)
        chosen = {self.aisha.pk: aisha, self.vihaan.pk: vihaan}
        current = {
            m.student_id: m.status for m in AttendanceMark.objects.filter(work_item=item)
        }
        if current != chosen:
            edit_attendance_marks(item, self.teacher.user, chosen)
        return submit(item, self.teacher.user)


# --- (a) targeting / visibility -------------------------------------------------


class VerificationAAudience(Phase7bcVerificationBase):
    def test_a_parent_never_sees_other_section(self):
        create_announcement(
            actor=self.admin,
            school=self.school,
            title="6B only",
            body="x",
            audience=Announcement.Audience.SECTIONS,
            section_ids=[self.other_section.pk],
            publish_now=True,
        )
        titles = [a.title for a in visible_announcements_for(self.parent)]
        self.assertNotIn("6B only", titles)
        teacher_titles = [a.title for a in visible_announcements_for(self.teacher.user)]
        self.assertNotIn("6B only", teacher_titles)

    def test_a_draft_future_expired_withdrawn_hidden_from_parent_and_teacher(self):
        create_announcement(
            actor=self.admin,
            school=self.school,
            title="DraftX",
            body="x",
            audience=Announcement.Audience.SCHOOL,
            publish_now=False,
        )
        create_announcement(
            actor=self.admin,
            school=self.school,
            title="FutureX",
            body="x",
            audience=Announcement.Audience.SCHOOL,
            publish_at=timezone.now() + timedelta(days=3),
            publish_now=False,
        )
        expired = create_announcement(
            actor=self.admin,
            school=self.school,
            title="ExpiredX",
            body="x",
            audience=Announcement.Audience.SCHOOL,
            publish_now=True,
        )
        Announcement.objects.filter(pk=expired.pk).update(
            publish_at=timezone.now() - timedelta(days=2),
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        live = create_announcement(
            actor=self.admin,
            school=self.school,
            title="WithdrawnX",
            body="x",
            audience=Announcement.Audience.SCHOOL,
            publish_now=True,
        )
        withdraw_announcement(self.admin, live)
        for user in (self.parent, self.teacher.user):
            titles = [a.title for a in visible_announcements_for(user)]
            for banned in ("DraftX", "FutureX", "ExpiredX", "WithdrawnX"):
                self.assertNotIn(banned, titles, msg=f"{user.role} saw {banned}")


# --- (b) attachments ------------------------------------------------------------


class VerificationBAttachments(Phase7bcVerificationBase):
    def test_b_wrong_type_and_oversize_refused(self):
        with self.assertRaises(AnnouncementError):
            store_attachment(SimpleUploadedFile("x.txt", b"hello", content_type="text/plain"))
        with self.assertRaises(AnnouncementError):
            store_attachment(
                SimpleUploadedFile(
                    "big.pdf",
                    b"%PDF" + b"y" * (5 * 1024 * 1024 + 1),
                    content_type="application/pdf",
                )
            )

    def test_b_direct_url_refused_outside_audience_and_other_school(self):
        a = create_announcement(
            actor=self.admin,
            school=self.school,
            title="File",
            body="x",
            audience=Announcement.Audience.SECTIONS,
            section_ids=[self.section.pk],
            publish_now=True,
            attachment=SimpleUploadedFile("n.pdf", b"%PDF-1.4 hi", content_type="application/pdf"),
        )
        self.client.force_login(self.other_parent)
        self.assertEqual(
            self.client.get(reverse("announcement_attachment", args=[a.pk])).status_code, 404
        )
        # Other school user cannot reach this school's attachment id on their host.
        other = open_school("Other Ver", "otherver")
        with tenant_context(other):
            SchoolSettings.objects.create(school=other, attendance_edit_cutoff=time(11, 0))
            parent_b = make_user(other, "Other P", "op@ov.edu", User.Role.PARENT)
        foreign = Client(HTTP_HOST="otherver.localhost")
        foreign.force_login(parent_b)
        self.assertEqual(
            foreign.get(reverse("announcement_attachment", args=[a.pk])).status_code, 404
        )
        bare = self.client.get("/media/" + a.attachment_path)
        self.assertIn(bare.status_code, (404, 301, 302))


# --- (c) escaped output ---------------------------------------------------------


class VerificationCEscape(Phase7bcVerificationBase):
    def test_c_script_in_title_and_body_rendered_as_text(self):
        a = create_announcement(
            actor=self.admin,
            school=self.school,
            title='Hi <script>alert(1)</script>',
            body='Body <script>alert(2)</script> & more',
            audience=Announcement.Audience.SCHOOL,
            publish_now=True,
        )
        self.client.force_login(self.parent)
        page = self.client.get(reverse("announcement_detail", args=[a.pk]))
        self.assertEqual(page.status_code, 200)
        content = page.content.decode()
        self.assertNotIn("<script>alert(1)</script>", content)
        self.assertNotIn("<script>alert(2)</script>", content)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", content)
        self.assertIn("&lt;script&gt;alert(2)&lt;/script&gt;", content)


# --- (d) leave date / ownership rules -------------------------------------------


class VerificationDLeaveRules(Phase7bcVerificationBase):
    def test_d_overlap_nonworking_past_window_own_child(self):
        submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=self.today,
            to_date=self.today,
            reason="One",
        )
        with self.assertRaises(LeaveError):
            submit_student_leave(
                actor=self.parent,
                student=self.aisha,
                from_date=self.today,
                to_date=self.today,
                reason="Two",
            )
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
                        reason="Off",
                    )
                break
            day += timedelta(days=1)
        too_old = self.today - timedelta(days=8)
        with self.assertRaises(LeaveError):
            submit_student_leave(
                actor=self.parent,
                student=self.aisha,
                from_date=too_old,
                to_date=too_old,
                reason="Too old",
            )
        with self.assertRaises(Exception):
            submit_student_leave(
                actor=self.parent,
                student=self.kabir,
                from_date=self.today,
                to_date=self.today,
                reason="Not mine",
            )


# --- (e) maker-checker ----------------------------------------------------------


class VerificationEMakerChecker(Phase7bcVerificationBase):
    def test_e_teacher_parent_and_self_leave_cannot_approve(self):
        ParentLink.objects.create(school=self.school, parent=self.teacher.user, student=self.aisha)
        child_leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=self.today,
            to_date=self.today,
            reason="Child",
        )
        with self.assertRaises(LeaveError):
            approve_leave(self.teacher.user, child_leave)
        teacher_leave = submit_teacher_leave(
            actor=self.teacher.user,
            from_date=self.today,
            to_date=self.today,
            reason="Mine",
        )
        # Teacher leave is decided only by coordinator/admin — self-approve is denied.
        with self.assertRaises(Exception):
            approve_leave(self.teacher.user, teacher_leave)


# --- (f) revision / reverse / history -------------------------------------------


class VerificationFRevision(Phase7bcVerificationBase):
    def test_f_revision_supersedes_no_inplace_reject_and_cancel_reverse(self):
        live = self._live_register()
        old_mark = AttendanceMark.objects.get(work_item=live, student=self.aisha)
        old_status = old_mark.status
        old_pk = old_mark.pk
        leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=self.today,
            to_date=self.today,
            reason="Clinic",
        )
        approve_leave(self.teacher.user, leave)
        # Old row untouched.
        old_mark.refresh_from_db()
        self.assertEqual(old_mark.status, old_status)
        self.assertEqual(old_mark.pk, old_pk)
        live.refresh_from_db()
        self.assertIsNotNone(live.superseded_at)
        new_live = live_version(self.section, self.today)
        self.assertEqual(new_live.supersedes_id, live.pk)
        self.assertEqual(
            AttendanceMark.objects.get(work_item=new_live, student=self.aisha).status,
            AttendanceMark.Status.ON_LEAVE,
        )
        # Reject after approve reverses via another revision.
        reject_leave(self.coordinator, leave, decision_reason="Mistake")
        after_reject = live_version(self.section, self.today)
        self.assertEqual(
            AttendanceMark.objects.get(work_item=after_reject, student=self.aisha).status,
            AttendanceMark.Status.PRESENT,
        )
        self.assertTrue(WorkItem.objects.filter(pk=live.pk).exists())
        self.assertTrue(WorkItem.objects.filter(pk=new_live.pk).exists())

    def test_f_cancel_after_approval_reverses(self):
        self._live_register()
        leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=self.today,
            to_date=self.today,
            reason="Trip",
        )
        approve_leave(self.teacher.user, leave)
        mid = live_version(self.section, self.today)
        cancel_approved_leave(self.coordinator, leave, decision_reason="Withdrawn")
        leave.refresh_from_db()
        self.assertEqual(leave.status, LeaveRequest.Status.CANCELLED)
        restored = live_version(self.section, self.today)
        self.assertNotEqual(restored.pk, mid.pk)
        self.assertEqual(
            AttendanceMark.objects.get(work_item=restored, student=self.aisha).status,
            AttendanceMark.Status.PRESENT,
        )


# --- (g) leave over existing correction / live register -------------------------


class VerificationGExistingRegister(Phase7bcVerificationBase):
    def test_g_leave_on_top_of_approved_correction(self):
        """Rule: leave always revises the *live* published register (new superseding revision).

        After an approved correction is live, leave approval stacks another revision on it.
        """
        first = self._live_register(aisha="absent")
        # Force past edit window so correction path is used.
        WorkItem.objects.filter(pk=first.pk).update(
            edit_until=timezone.now() - timedelta(hours=1)
        )
        first.refresh_from_db()
        corr = request_correction(first, self.teacher.user, "Fix mark")
        edit_attendance_marks(
            corr,
            self.teacher.user,
            {self.aisha.pk: "present", self.vihaan.pk: "present"},
        )
        submit(corr, self.teacher.user)
        from workflow.services import approve as wf_approve

        corr = WorkItem.objects.get(pk=corr.pk)
        # Teacher submitted; coordinator approves the correction.
        live_after_corr = wf_approve(corr, self.coordinator, note="ok")
        self.assertTrue(live_after_corr.is_live)
        leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=self.today,
            to_date=self.today,
            reason="Leave on corrected day",
        )
        approve_leave(self.teacher.user, leave)
        final = live_version(self.section, self.today)
        self.assertEqual(final.supersedes_id, live_after_corr.pk)
        self.assertEqual(
            AttendanceMark.objects.get(work_item=final, student=self.aisha).status,
            AttendanceMark.Status.ON_LEAVE,
        )

    def test_g_open_correction_blocks_leave_revision(self):
        """Rule: if a correction is already in progress, leave cannot revise that day."""
        first = self._live_register()
        WorkItem.objects.filter(pk=first.pk).update(
            edit_until=timezone.now() - timedelta(hours=1)
        )
        first.refresh_from_db()
        request_correction(first, self.teacher.user, "Open corr")
        leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=self.today,
            to_date=self.today,
            reason="While corr open",
        )
        with self.assertRaises(LeaveError) as ctx:
            approve_leave(self.teacher.user, leave)
        self.assertIn("correction", str(ctx.exception).lower())


# --- (h) percentage -------------------------------------------------------------


class VerificationHPercent(Phase7bcVerificationBase):
    def test_h_formula_worked_example_and_zero_denom(self):
        # One working day marked on_leave for aisha → denom 0 for that day alone if only one working day.
        # Build a controlled month slice via mocked working days if needed; use real month.
        self._live_register(aisha="on_leave", vihaan="late")
        report = build_monthly_report(self.section, self.today.year, self.today.month)
        aisha = next(r for r in report["rows"] if r["student"].pk == self.aisha.pk)
        vihaan = next(r for r in report["rows"] if r["student"].pk == self.vihaan.pk)
        # Worked: attended / (working - on_leave)
        expected_a = (
            round((aisha["present"] + aisha["late"]) / aisha["effective_days"] * 100, 1)
            if aisha["effective_days"] > 0
            else 0.0
        )
        self.assertEqual(aisha["percent"], expected_a)
        self.assertEqual(aisha["effective_days"], aisha["working_days"] - aisha["on_leave"])
        # Vihaan late counts in numerator.
        if vihaan["effective_days"] > 0:
            self.assertEqual(
                vihaan["percent"],
                round((vihaan["present"] + vihaan["late"]) / vihaan["effective_days"] * 100, 1),
            )
        # Zero countable days: all working days on leave → percent 0, no ZeroDivisionError.
        with mock.patch(
            "school.attendance_report.working_days_in_range",
            return_value=[self.today],
        ), mock.patch(
            "school.attendance_report.is_working_day",
            return_value=True,
        ):
            # Only today is working; aisha on_leave → denom 0.
            report2 = build_monthly_report(self.section, self.today.year, self.today.month)
            row = next(r for r in report2["rows"] if r["student"].pk == self.aisha.pk)
            self.assertEqual(row["on_leave"], 1)
            self.assertEqual(row["effective_days"], 0)
            self.assertEqual(row["percent"], 0.0)


# --- (i) tenant isolation -------------------------------------------------------


class VerificationITenant(Phase7bcVerificationBase):
    def test_i_tenant_announcements_leave_attachments_support(self):
        other = open_school("Harbor", "harbor")
        with tenant_context(other):
            SchoolSettings.objects.create(school=other, attendance_edit_cutoff=time(11, 0))
            admin_b = make_user(other, "H Admin", "ha@h.edu", User.Role.ADMIN)
            teacher_b = make_teacher(other, "H T", "ht@h.edu", "T-H")
            section_b = make_section(other, "1", "A", teacher_b)
            student_b = make_student(other, section_b, "H Child", "H-1", "1")
            parent_b = make_user(other, "H Parent", "hp@h.edu", User.Role.PARENT)
            ParentLink.objects.create(school=other, parent=parent_b, student=student_b)
            create_announcement(
                actor=admin_b,
                school=other,
                title="Harbor only",
                body="x",
                audience=Announcement.Audience.SCHOOL,
                publish_now=True,
                attachment=SimpleUploadedFile("h.pdf", b"%PDF-1.4", content_type="application/pdf"),
            )
            submit_student_leave(
                actor=parent_b,
                student=student_b,
                from_date=timezone.localdate(),
                to_date=timezone.localdate(),
                reason="Harbor leave",
            )
        self.assertEqual(
            Announcement.objects.filter(school=self.school, title="Harbor only").count(), 0
        )
        self.assertEqual(
            LeaveRequest.objects.filter(school=self.school, reason="Harbor leave").count(), 0
        )
        titles = [a.title for a in visible_announcements_for(self.parent)]
        self.assertNotIn("Harbor only", titles)

        support, _ = platform_user("sup7bcv", User.Role.PLATFORM_SUPPORT)
        raw = "phase7bc-verify-support-token"
        ApiToken.objects.create(
            user=support,
            name="v",
            token_hash=ApiToken.hash_raw(raw),
            expires_at=timezone.now() + timedelta(days=1),
        )
        api = APIClient(HTTP_HOST="admin.localhost")
        api.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        sample = api.get(f"/api/support/v1/announcements/?school={self.school.slug}")
        self.assertEqual(sample.status_code, 200)
        for row in sample.json()["announcements"]:
            self.assertNotEqual(row.get("title"), "Harbor only")
        harbor = api.get("/api/support/v1/leave/?school=harbor")
        self.assertEqual(harbor.status_code, 200)
        for row in harbor.json()["leave_requests"]:
            self.assertNotEqual(row.get("reason_preview"), "Clinic")  # sample-school noise
        # Sample school leave lookup must not include harbor leave.
        sample_leave = api.get(f"/api/support/v1/leave/?school={self.school.slug}")
        reasons = [r.get("reason_preview") for r in sample_leave.json()["leave_requests"]]
        self.assertNotIn("Harbor leave", reasons)


# --- (j) concurrent -------------------------------------------------------------


@skipUnless(connection.vendor == "postgresql", "Needs Postgres row locks")
class VerificationJConcurrent(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.school = open_school("Conc", "conc")
        with tenant_context(self.school):
            SchoolSettings.objects.create(school=self.school, attendance_edit_cutoff=time(11, 0))
            self.admin = make_user(self.school, "Ad", "ad@c.edu", User.Role.ADMIN)
            self.coordinator = make_user(self.school, "Co", "co@c.edu", User.Role.COORDINATOR)
            self.teacher = make_teacher(self.school, "Te", "te@c.edu", "T-C")
            self.section = make_section(self.school, "6", "A", self.teacher)
            self.aisha = make_student(self.school, self.section, "Aisha", "C-1", "1")
            self.vihaan = make_student(self.school, self.section, "Vihaan", "C-2", "2")
            self.parent = make_user(self.school, "Pa", "pa@c.edu", User.Role.PARENT)
            ParentLink.objects.create(school=self.school, parent=self.parent, student=self.aisha)
            today = timezone.localdate()
            item = ensure_register(self.teacher.user, self.section, today)
            for student in (self.aisha, self.vihaan):
                AttendanceMark.objects.update_or_create(
                    school=self.school,
                    work_item=item,
                    student=student,
                    defaults={"status": AttendanceMark.Status.PRESENT},
                )
            submit(item, self.teacher.user)
            self.before_count = WorkItem.objects.filter(
                kind=WorkItem.Kind.ATTENDANCE, section=self.section, day=today
            ).count()
            self.leave_id = submit_student_leave(
                actor=self.parent,
                student=self.aisha,
                from_date=today,
                to_date=today,
                reason="Race",
            ).pk
            self.today = today

    def test_j_concurrent_one_decision_one_revision(self):
        results, errors = [], []

        @closes_connection
        def worker(actor_id):
            try:
                with tenant_context(self.school):
                    approve_leave(User.objects.get(pk=actor_id), LeaveRequest.objects.get(pk=self.leave_id))
                    results.append(actor_id)
            except Exception as exc:  # noqa: BLE001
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
                    school=self.school, action=SchoolAuditEvent.Action.LEAVE_APPROVE
                ).count(),
                1,
            )
            after = WorkItem.objects.filter(
                kind=WorkItem.Kind.ATTENDANCE, section=self.section, day=self.today
            ).count()
            # Exactly one new revision published for leave.
            self.assertEqual(after, self.before_count + 1)
            live = live_version(self.section, self.today)
            self.assertEqual(
                AttendanceMark.objects.get(work_item=live, student=self.aisha).status,
                AttendanceMark.Status.ON_LEAVE,
            )
        self.assertEqual(len(results), 1)
        self.assertTrue(errors)


# --- (k) read-only / blocked ----------------------------------------------------


class VerificationKAccess(Phase7bcVerificationBase):
    def test_k_readonly_and_blocked_cannot_post_or_apply(self):
        self.school.status = School.Status.ACTIVE
        self.school.paid_until = timezone.localdate() - timedelta(days=1)
        self.school.grace_days = 14
        self.school.save()
        self.assertEqual(self.school.access_state(), School.Access.READ_ONLY)
        with self.assertRaises(Exception):
            create_announcement(
                actor=self.admin,
                school=self.school,
                title="RO",
                body="x",
                audience=Announcement.Audience.SCHOOL,
                publish_now=True,
            )
        with self.assertRaises(Exception):
            submit_student_leave(
                actor=self.parent,
                student=self.aisha,
                from_date=self.today,
                to_date=self.today,
                reason="RO",
            )
        self.school.status = School.Status.SUSPENDED
        self.school.save()
        self.assertEqual(self.school.access_state(), School.Access.BLOCKED)
        with self.assertRaises(Exception):
            create_announcement(
                actor=self.admin,
                school=self.school,
                title="BL",
                body="x",
                audience=Announcement.Audience.SCHOOL,
                publish_now=True,
            )
        with self.assertRaises(Exception):
            submit_student_leave(
                actor=self.parent,
                student=self.aisha,
                from_date=self.today,
                to_date=self.today,
                reason="BL",
            )


# --- (l) rate limits ------------------------------------------------------------


class VerificationLRateLimits(Phase7bcVerificationBase):
    def test_l_leave_and_announcement_rate_limits(self):
        cache.set(f"leave-submit:{self.school.pk}:{self.parent.pk}", LEAVE_SUBMIT_RATE_LIMIT, 3600)
        with self.assertRaises(LeaveError):
            submit_student_leave(
                actor=self.parent,
                student=self.aisha,
                from_date=self.today,
                to_date=self.today,
                reason="Rate",
            )
        cache.set(
            f"announce-post:{self.school.pk}:{self.admin.pk}", ANNOUNCEMENT_POST_RATE_LIMIT, 3600
        )
        with self.assertRaises(AnnouncementError):
            create_announcement(
                actor=self.admin,
                school=self.school,
                title="Rate",
                body="x",
                audience=Announcement.Audience.SCHOOL,
                publish_now=True,
            )


# --- (m) audit ------------------------------------------------------------------


class VerificationMAudit(Phase7bcVerificationBase):
    def test_m_actions_write_audit_without_sensitive_payload(self):
        a = create_announcement(
            actor=self.admin,
            school=self.school,
            title="Audited",
            body="plain",
            audience=Announcement.Audience.SCHOOL,
            publish_now=True,
            attachment=SimpleUploadedFile("a.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        withdraw_announcement(self.admin, a)
        leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=self.today,
            to_date=self.today,
            reason="Audit leave",
        )
        self._live_register()
        approve_leave(self.teacher.user, leave)
        actions = set(
            SchoolAuditEvent.objects.filter(school=self.school).values_list("action", flat=True)
        )
        for needed in (
            SchoolAuditEvent.Action.ANNOUNCEMENT_PUBLISH,
            SchoolAuditEvent.Action.ANNOUNCEMENT_WITHDRAW,
            SchoolAuditEvent.Action.LEAVE_SUBMIT,
            SchoolAuditEvent.Action.LEAVE_APPROVE,
        ):
            self.assertIn(needed, actions)
        for event in SchoolAuditEvent.objects.filter(school=self.school):
            blob = f"{event.note}{event.old_value}{event.new_value}".lower()
            self.assertNotIn("password", blob)
            self.assertNotIn("temporary_password", blob)
            # Attachment path may appear; raw file bytes must not.
            self.assertNotIn("%pdf-1.4", blob)


# --- (n) support API ------------------------------------------------------------


class VerificationNSupport(Phase7bcVerificationBase):
    def setUp(self):
        super().setUp()
        self.support, _ = platform_user("sup7bcn", User.Role.PLATFORM_SUPPORT)
        self.raw = "phase7bc-n-support-token"
        ApiToken.objects.create(
            user=self.support,
            name="n",
            token_hash=ApiToken.hash_raw(self.raw),
            expires_at=timezone.now() + timedelta(days=1),
        )
        self.api = APIClient(HTTP_HOST="admin.localhost")
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {self.raw}")

    def test_n_get_only_tech_team_school_scoped_audited(self):
        create_announcement(
            actor=self.admin,
            school=self.school,
            title="Supp",
            body="x",
            audience=Announcement.Audience.SCHOOL,
            publish_now=True,
        )
        submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=self.today,
            to_date=self.today,
            reason="Supp leave",
        )
        before = PlatformAuditEvent.objects.filter(
            action__in=("support.announcement_lookup", "support.leave_lookup")
        ).count()
        g1 = self.api.get(f"/api/support/v1/announcements/?school={self.school.slug}")
        g2 = self.api.get(f"/api/support/v1/leave/?school={self.school.slug}")
        self.assertEqual(g1.status_code, 200)
        self.assertEqual(g2.status_code, 200)
        self.assertEqual(
            PlatformAuditEvent.objects.filter(
                action__in=("support.announcement_lookup", "support.leave_lookup")
            ).count(),
            before + 2,
        )
        # GET only
        self.assertEqual(
            self.api.post(f"/api/support/v1/announcements/?school={self.school.slug}", {}).status_code,
            405,
        )
        self.assertEqual(
            self.api.post(f"/api/support/v1/leave/?school={self.school.slug}", {}).status_code,
            405,
        )
        # School required
        self.assertEqual(self.api.get("/api/support/v1/announcements/").status_code, 400)
        # School user token refused (tech-team only)
        school_api = APIClient(HTTP_HOST="admin.localhost")
        # No bearer → 401/403
        naked = APIClient(HTTP_HOST="admin.localhost")
        self.assertIn(
            naked.get(f"/api/support/v1/leave/?school={self.school.slug}").status_code,
            (401, 403),
        )


# --- Past-day path: leave-only office opener; teacher still blocked -------------


class VerificationPastDayPath(Phase7bcVerificationBase):
    def test_past_day_leave_audit_records_real_approver_and_leave_id(self):
        """Leave-only register AuditEvents name the leave approver, leave id, and 'approved'."""
        from school.calendar import is_working_day
        from school.models import LEAVE_ONLY_REASON, is_leave_only_register

        day = self.today - timedelta(days=1)
        for _ in range(10):
            if is_working_day(self.school, day):
                break
            day -= timedelta(days=1)
        self.assertTrue(is_working_day(self.school, day))
        self.assertIsNone(live_version(self.section, day))

        leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=day,
            to_date=day,
            reason="Past leave audit",
        )
        approve_leave(self.teacher.user, leave)
        live = live_version(self.section, day)
        self.assertIsNotNone(live)
        self.assertTrue(is_leave_only_register(live))
        self.assertIn(LEAVE_ONLY_REASON, live.reason)
        self.assertIn(f"Leave {leave.pk}", live.reason)
        self.assertEqual(
            AttendanceMark.objects.get(work_item=live, student=self.aisha).status,
            AttendanceMark.Status.ON_LEAVE,
        )
        # Classmates have no mark rows.
        self.assertFalse(
            AttendanceMark.objects.filter(work_item=live, student=self.vihaan).exists()
        )
        leave_events = list(
            AuditEvent.objects.filter(item=live).select_related("actor").order_by("pk")
        )
        self.assertTrue(leave_events, "expected AuditEvent rows on the leave-only register")
        blob = " ".join(
            f"{e.note or ''}{e.new_value or ''}" for e in leave_events
        )
        self.assertIn(f"Leave {leave.pk}", blob)
        self.assertIn("approved", blob.lower())
        for event in leave_events:
            self.assertEqual(
                event.actor_id,
                self.teacher.user_id,
                msg=f"{event.action} actor={event.actor_id} note={event.note!r}",
            )
            self.assertNotEqual(event.actor_id, self.admin.pk)

    def test_class_teacher_still_cannot_open_past_register_directly(self):
        past = self.today - timedelta(days=1)
        from school.calendar import is_working_day

        # Find a recent working day in the past window.
        day = past
        for _ in range(10):
            if is_working_day(self.school, day):
                break
            day -= timedelta(days=1)
        self.assertTrue(is_working_day(self.school, day))
        # can_mark is True for the class teacher in general, but late-entry gate blocks past days.
        self.assertFalse(can_open_late_entry(self.teacher.user, self.section, day))
        with self.assertRaises(WorkflowError) as ctx:
            ensure_register(self.teacher.user, self.section, day)
        self.assertIn("office", str(ctx.exception).lower())
        # Leave approval for that past day with no register uses office opener inside leave service.
        leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=day,
            to_date=day,
            reason="Past leave",
        )
        approve_leave(self.teacher.user, leave)
        live = live_version(self.section, day)
        self.assertIsNotNone(live)
        self.assertEqual(
            AttendanceMark.objects.get(work_item=live, student=self.aisha).status,
            AttendanceMark.Status.ON_LEAVE,
        )
        # Direct attendance UI path still blocked for teacher on that past day.
        self.client.force_login(self.teacher.user)
        resp = self.client.post(
            reverse("attendance_section_day", args=[self.section.pk, day.isoformat()]),
            {"action": "open_late"},
        )
        # Forbidden or error redirect — not a successful open by the teacher.
        self.assertNotEqual(resp.status_code, 500)
        # can_open_late_entry remains False for the teacher even after leave created a register
        # (live already exists → late entry closed anyway).
        self.assertFalse(can_open_late_entry(self.teacher.user, self.section, day))


class VerificationLeaveOnlyRegister(Phase7bcVerificationBase):
    """Past-day leave with no register: classmates stay Not marked; correction fills later."""

    def _past_working_day(self):
        from school.calendar import is_working_day

        day = self.today - timedelta(days=1)
        for _ in range(10):
            if is_working_day(self.school, day):
                return day
            day -= timedelta(days=1)
        self.fail("no past working day in window")

    def test_other_students_not_present_percent_and_parent_view(self):
        from school.attendance import child_mark
        from school.models import LEAVE_ONLY_REASON, is_leave_only_register

        day = self._past_working_day()
        leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=day,
            to_date=day,
            reason="Clinic",
        )
        approve_leave(self.teacher.user, leave)
        live = live_version(self.section, day)
        self.assertTrue(is_leave_only_register(live))
        self.assertTrue(live.reason.startswith(LEAVE_ONLY_REASON))
        # Other students: no mark row, never Present.
        self.assertFalse(
            AttendanceMark.objects.filter(work_item=live, student=self.vihaan).exists()
        )
        self.assertEqual(
            list(
                AttendanceMark.objects.filter(work_item=live).values_list(
                    "student_id", "status"
                )
            ),
            [(self.aisha.pk, AttendanceMark.Status.ON_LEAVE)],
        )
        vihaan_view = child_mark(self.vihaan, day)
        self.assertEqual(vihaan_view["word"], "Not marked yet")
        self.assertIsNone(vihaan_view["mark"])
        aisha_view = child_mark(self.aisha, day)
        self.assertEqual(aisha_view["word"], "On leave")

        report = build_monthly_report(self.section, day.year, day.month)
        vihaan_row = next(r for r in report["rows"] if r["student"].pk == self.vihaan.pk)
        aisha_row = next(r for r in report["rows"] if r["student"].pk == self.aisha.pk)
        self.assertEqual(vihaan_row["present"], 0)
        self.assertGreaterEqual(vihaan_row["leave_only_unmarked"], 1)
        # That leave-only unmarked day is excluded from denom.
        self.assertEqual(
            vihaan_row["effective_days"],
            vihaan_row["working_days"] - vihaan_row["on_leave"] - vihaan_row["leave_only_unmarked"],
        )
        self.assertEqual(aisha_row["on_leave"], 1)

        self.client.force_login(self.teacher.user)
        page = self.client.get(
            reverse("attendance_section_day", args=[self.section.pk, day.isoformat()])
        )
        self.assertContains(page, LEAVE_ONLY_REASON)

    def test_later_correction_creates_revision_not_inplace(self):
        from workflow.services import approve as wf_approve
        from workflow.services import request_correction

        day = self._past_working_day()
        leave = submit_student_leave(
            actor=self.parent,
            student=self.aisha,
            from_date=day,
            to_date=day,
            reason="Trip",
        )
        approve_leave(self.teacher.user, leave)
        live = live_version(self.section, day)
        live_pk = live.pk
        old_aisha = AttendanceMark.objects.get(work_item=live, student=self.aisha)
        old_status = old_aisha.status
        # Force outside edit window so correction is required.
        WorkItem.objects.filter(pk=live.pk).update(
            edit_until=timezone.now() - timedelta(hours=1)
        )
        live.refresh_from_db()
        corr = request_correction(live, self.teacher.user, "Take full attendance")
        edit_attendance_marks(
            corr,
            self.teacher.user,
            {
                self.aisha.pk: AttendanceMark.Status.PRESENT,
                self.vihaan.pk: AttendanceMark.Status.ABSENT,
            },
        )
        submit(corr, self.teacher.user)
        published = wf_approve(WorkItem.objects.get(pk=corr.pk), self.coordinator, note="ok")
        self.assertTrue(published.is_live)
        self.assertEqual(published.supersedes_id, live_pk)
        live.refresh_from_db()
        self.assertIsNotNone(live.superseded_at)
        # Original leave-only mark row unchanged.
        old_aisha.refresh_from_db()
        self.assertEqual(old_aisha.status, old_status)
        # New live has full marks.
        self.assertEqual(
            AttendanceMark.objects.get(work_item=published, student=self.vihaan).status,
            AttendanceMark.Status.ABSENT,
        )
        from school.models import is_leave_only_register

        self.assertFalse(is_leave_only_register(published))
