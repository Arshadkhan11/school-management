"""Teacher AI helper: who sees it, what leaves the app, the monthly limit, and failures.

The real Anthropic package runs against a pretend server, so `self.sent` is exactly what would
have left the app.
"""

import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import anthropic
import httpx2
from django.core.exceptions import PermissionDenied
from django.test import override_settings
from django.urls import reverse

from karobapaar.platform.services import PlatformError, set_ai_limit
from school.ai import MAX_ROUNDS, LookupProblem, TeacherRecords, ask, questions_left
from school.attendance import school_today
from school.models import (
    AiUsage,
    AttendanceMark,
    ConsentPurpose,
    ExamSubject,
    LeaveRequest,
    ParentLink,
    PlatformPrivacyNoticeDraft,
    PrivacyNotice,
    SchoolSettings,
    Teacher,
    User,
)
from school.marks import ensure_marks_draft, save_mark_entries
from school.privacy import (
    copy_draft_to_school,
    publish_notice,
    record_consent_batch,
    students_allowed_for_ai,
)
from school.tenancy import tenant_context
from school.tests.test_phase1 import make_section, make_student, make_teacher, make_user, open_school
from school.tests.test_phase2b import platform_user
from school.tests.test_phase6_marks import MarksFixtures, _exam, _subject
from workflow.models import WorkItem


def text(words):
    return {"stop_reason": "end_turn", "content": [{"type": "text", "text": words}]}


def look_up(name, **arguments):
    return {
        "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": f"toolu_{name}", "name": name, "input": arguments}],
    }


@override_settings(AI_API_KEY="test-only")
class AiCase(MarksFixtures):
    def setUp(self):
        super().setUp()
        SchoolSettings.objects.filter(school=self.school).update(ai_monthly_questions=50)
        self.user = self.teacher.user
        self.kabir = make_student(self.school, self.section, "Kabir Mehta", "AI-2", "22")
        self.notice = publish_notice(
            school=self.school,
            notice=copy_draft_to_school(school=self.school, actor=self.admin),
            actor=self.admin,
        )
        self.mother = self.parent  # Aisha's, from MarksFixtures
        self.agree(self.mother, True)
        self.agree(self.add_parent("Dev Mehta", "dev", self.kabir), False)
        self.client.force_login(self.user)
        self.replies, self.sent = [], []
        self.status = 200
        client = anthropic.Anthropic(
            api_key="test-only",
            max_retries=0,
            http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(self.pretend)),
        )
        patcher = patch("school.ai._client", return_value=client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def pretend(self, request):
        self.sent.append(json.loads(request.content))
        if self.status != 200:
            return httpx2.Response(
                self.status, json={"type": "error", "error": {"type": "api_error", "message": "no"}}
            )
        reply = self.replies.pop(0)
        return httpx2.Response(
            200,
            json={
                "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
                "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 20}, **reply,
            },
        )

    def add_parent(self, name, username, child):
        user = make_user(self.school, name, f"{username}@x.test", User.Role.PARENT, username)
        ParentLink.objects.create(school=self.school, parent=user, student=child)
        return user

    def agree(self, parent, yes):
        record_consent_batch(
            school=self.school,
            parent=parent,
            notice=self.notice,
            decisions={ConsentPurpose.CORE_SCHOOL_SERVICE: True, ConsentPurpose.AI_FEATURES: yes},
            source_ip="127.0.0.1",
        )

    def absent(self, *students, days=3):
        for back in range(1, days + 1):
            item = WorkItem.objects.create(
                school=self.school, kind=WorkItem.Kind.ATTENDANCE, title="Register",
                section=self.section, day=school_today() - timedelta(days=back),
                state=WorkItem.State.PUBLISHED, created_by=self.user, submitted_by=self.user,
            )
            for student in students:
                AttendanceMark.objects.create(
                    school=self.school, work_item=item, student=student, status="absent"
                )

    def post(self, question, **headers):
        return self.client.post(reverse("ask_ai"), {"question": question}, **headers)

    def used(self):
        row = AiUsage.objects.filter(school=self.school).first()
        return row.questions if row else 0


class WhoSeesItTests(AiCase):
    def test_teacher_sees_the_menu_and_page(self):
        self.assertContains(self.client.get(reverse("home")), reverse("ask_ai"))
        response = self.client.get(reverse("ask_ai"))
        self.assertContains(response, "50 questions left")
        self.assertIn("no-store", response["Cache-Control"])

    def test_off_without_a_key_or_a_limit(self):
        with override_settings(AI_API_KEY=""):
            self.assertEqual(self.client.get(reverse("ask_ai")).status_code, 404)
            self.assertNotContains(self.client.get(reverse("home")), reverse("ask_ai"))
        SchoolSettings.objects.filter(school=self.school).update(ai_monthly_questions=0)
        self.assertEqual(self.post("Hello").status_code, 404)
        self.assertEqual(self.sent, [])

    def test_other_roles_are_refused(self):
        for user in (self.admin, self.coordinator, self.mother):
            self.client.force_login(user)
            self.assertEqual(self.post("Hello").status_code, 403, user.role)
        self.assertEqual(self.sent, [])

    def test_archived_teacher_is_refused(self):
        Teacher.objects.filter(pk=self.teacher.pk).update(archived_at="2026-01-01T00:00Z")
        self.assertEqual(self.client.get(reverse("ask_ai")).status_code, 404)


class ConsentTests(AiCase):
    def allowed(self, child):
        return child.pk in students_allowed_for_ai(self.school, [child.pk])

    def test_needs_a_yes_and_no_parent_saying_no(self):
        self.assertTrue(self.allowed(self.aisha))
        self.assertFalse(self.allowed(self.kabir))
        self.assertFalse(self.allowed(make_student(self.school, self.section, "No Parent", "AI-3", "23")))
        father = self.add_parent("Omar Rahman", "omar", self.aisha)
        self.assertTrue(self.allowed(self.aisha))
        self.agree(father, False)
        self.assertFalse(self.allowed(self.aisha))
        self.agree(father, True)
        self.assertTrue(self.allowed(self.aisha))

    def test_a_parent_turning_ai_off_takes_effect_at_once(self):
        self.client.force_login(self.mother)
        self.client.post(reverse("consent_history"), {"purpose": "ai_features", "student": self.aisha.pk})
        self.client.force_login(self.user)
        self.assertContains(self.post("How is Aisha Rahman?"), "have not agreed to AI")
        self.assertEqual(self.sent, [])

    def test_yes_ends_with_a_new_notice_or_an_unlinked_parent(self):
        ParentLink.objects.filter(parent=self.mother).delete()
        self.assertFalse(self.allowed(self.aisha))
        ParentLink.objects.create(school=self.school, parent=self.mother, student=self.aisha)
        self.assertTrue(self.allowed(self.aisha))
        newer = PrivacyNotice.objects.create(school=self.school, version="2", title="New", body="New")
        publish_notice(school=self.school, notice=newer, actor=self.admin)
        self.assertFalse(self.allowed(self.aisha))


class AskingTests(AiCase):
    def test_answer_uses_records_and_never_sends_a_child_without_consent(self):
        self.absent(self.aisha, self.kabir)
        self.replies = [look_up("often_absent"), text("Aisha Rahman, <b>3 days</b>.")]
        response = self.post("Who is often absent?")
        self.assertContains(response, "Aisha Rahman, &lt;b&gt;3 days&lt;/b&gt;.")
        self.assertContains(response, "1 student was left out")
        self.assertContains(response, reverse("absences"))
        everything = json.dumps(self.sent)
        self.assertIn("Aisha Rahman", everything)
        for private in ("Kabir", "9000000888", "Guardian", "2401"):
            self.assertNotIn(private, everything)
        result = json.loads(self.sent[1]["messages"][-1]["content"][0]["content"])
        self.assertEqual(result["left_out"], 1)
        self.assertEqual(result["students"][0]["latest_days_in_a_row"], 3)
        self.assertEqual(self.used(), 1)
        row = AiUsage.objects.get(school=self.school)
        self.assertEqual((row.input_tokens, row.output_tokens), (200, 40))

    def test_small_screen_update_returns_only_the_answer(self):
        self.replies = [text("Hello")]
        response = self.post("Hi", HTTP_HX_REQUEST="true")
        self.assertContains(response, 'id="ask-answer"')
        self.assertNotContains(response, "<html")

    def test_naming_a_child_without_consent_stops_before_sending(self):
        response = self.post("How is kabir   MEHTA doing?")
        self.assertContains(response, "have not agreed to AI")
        self.assertEqual((self.sent, self.used()), ([], 0))

    def test_empty_and_long_questions_are_not_sent(self):
        self.assertContains(self.post("   "), "Type a question first")
        self.assertContains(self.post("x" * 501), "under 500 characters")
        self.assertEqual(self.sent, [])

    def test_limit_is_shared_by_the_school(self):
        SchoolSettings.objects.filter(school=self.school).update(ai_monthly_questions=1)
        self.replies = [text("One")]
        self.assertContains(self.post("First"), "0 questions left")
        self.client.force_login(self.other_teacher.user)
        self.assertContains(self.post("Second"), "used all its AI questions")
        self.assertEqual((len(self.sent), self.used()), (1, 1))

    def test_failures_are_plain_and_not_counted(self):
        self.status = 529
        with self.assertLogs("karobapaar.ai", "WARNING") as logs:
            self.assertContains(self.post("Secret question"), "could not answer just now")
        self.assertNotIn("Secret", " ".join(logs.output))
        self.status = 200
        self.replies = [{"stop_reason": "refusal", "content": []}]
        with self.assertLogs("karobapaar.ai", "WARNING"):
            self.assertContains(self.post("Hi"), "could not finish")
        self.replies = [look_up("my_classes") for _ in range(MAX_ROUNDS)]
        self.assertContains(self.post("Hi"), "could not finish")
        self.assertEqual(self.used(), 0)
        self.assertEqual(questions_left(self.school), 50)

    def test_an_unexpected_error_is_plain_and_reports_only_its_type(self):
        self.replies = [{"stop_reason": "end_turn", "content": [], "usage": None}]
        with self.assertLogs("karobapaar.ai", "WARNING") as logs:
            self.assertContains(self.post("Secret question"), "could not answer just now")
        self.assertNotIn("Secret", " ".join(logs.output))
        self.assertEqual(self.used(), 0)

    def test_a_broken_lookup_does_not_break_the_answer_or_leak(self):
        self.replies = [look_up("often_absent"), look_up("no_such_tool"), text("Sorry")]
        with patch("school.ai.often_absent", side_effect=ValueError("Aisha Rahman")):
            with self.assertLogs("karobapaar.ai", "WARNING") as logs:
                self.assertEqual(ask(self.user, "Who?").text, "Sorry")
        self.assertNotIn("Aisha", " ".join(logs.output) + json.dumps(self.sent))


class LookupTests(AiCase):
    def setUp(self):
        super().setUp()
        self.records = TeacherRecords(self.user)

    def test_another_teachers_class_is_refused(self):
        for call in (
            lambda: self.records.run("attendance_on_day", {"class_name": "7 B", "day": str(school_today())}),
            lambda: self.records.run("attendance_for_month", {"class_name": "7B", "month": f"{school_today():%Y-%m}"}),
            lambda: self.records.run("class_marks", {"class_name": "7 B", "subject": "Mathematics"}),
        ):
            with self.assertRaises(LookupProblem):
                call()
        stranger = make_student(self.school, self.other_section, "Zoya Elsewhere", "AI-9", "9")
        self.agree(self.add_parent("Z Parent", "zp", stranger), True)
        found = self.records.run("student_attendance", {"student_name": "Zoya", "month": f"{school_today():%Y-%m}"})
        self.assertEqual(found["students"], [])

    def test_another_school_is_invisible(self):
        other = open_school("Lakeview Academy", "lakeview")
        with tenant_context(other):
            teacher = make_teacher(other, "Lake Teacher", "lake@x.test", "T-L")
            make_student(other, make_section(other, "7", "A", teacher), "Aisha Lake", "L-1")
        month = f"{school_today():%Y-%m}"
        found = self.records.run("student_attendance", {"student_name": "Aisha", "month": month})
        self.assertEqual(found["name"], "Aisha Rahman")

    def test_bad_inputs_are_refused(self):
        for name, given in (
            ("attendance_on_day", {"class_name": "7 A", "day": "yesterday"}),
            ("attendance_on_day", {"class_name": "7 A"}),
            ("attendance_for_month", {"class_name": "7 A", "month": "2999-01"}),
            ("often_absent", {"school": 2}),
            ("_share", {"students": []}),
            ("student_leave", {"from_day": "2026-02-01", "to_day": "2026-01-01"}),
        ):
            with self.assertRaises(LookupProblem, msg=name):
                self.records.run(name, given)

    def test_day_and_month_match_the_register(self):
        self.absent(self.aisha, self.kabir, days=1)
        day = school_today() - timedelta(days=1)
        shown = self.records.run("attendance_on_day", {"class_name": "Class 7-A", "day": str(day)})
        if "no_school" not in shown:  # yesterday can be a Sunday
            self.assertEqual([(s["name"], s["status"]) for s in shown["students"]], [("Aisha Rahman", "Absent")])
            month = self.records.run("attendance_for_month", {"class_name": "7 a", "month": f"{day:%Y-%m}"})
            self.assertEqual(month["students"][0]["absent"], 1)

    def test_leave_reason_is_never_shared(self):
        today = school_today()
        LeaveRequest.objects.create(
            school=self.school, kind="student", student=self.aisha, from_date=today, to_date=today,
            reason="Hospital visit", submitted_by=self.mother,
        )
        found = self.records.run("student_leave", {"from_day": str(today), "to_day": str(today)})
        self.assertEqual(found["leave"][0]["status"], "waiting")
        self.assertNotIn("Hospital", json.dumps(found, default=str))

    def test_marks_are_approved_only_and_only_for_consenting_children(self):
        subject = self.records.taught[0]["subject"]
        exam = _exam(self.school, name="Half Yearly", term="2", year="2026-27")
        ExamSubject.objects.create(school=self.school, exam=exam, subject=subject, max_marks=80)
        item = ensure_marks_draft(self.user, exam, subject, self.section)
        save_mark_entries(
            item, self.user,
            [{"student": s, "status": "scored", "marks": Decimal("64")} for s in (self.aisha, self.kabir, self.vihaan)],
        )
        asked = {"class_name": self.section.label, "subject": subject.name.lower()}
        before = self.records.run("class_marks", asked)
        self.assertEqual([e["status"] for e in before["exams"]], ["no approved marks yet"])
        WorkItem.objects.filter(pk=item.pk).update(state=WorkItem.State.APPROVED)
        after = self.records.run("class_marks", asked)
        self.assertEqual([(s["name"], s["marks"]) for s in after["students"]], [("Aisha Rahman", {"Half Yearly": 64.0})])
        self.assertGreaterEqual(after["left_out"], 1)

    def test_subject_the_teacher_does_not_teach_is_refused(self):
        _subject(self.school, "History", "HIST")
        with self.assertRaises(LookupProblem):
            self.records.run("class_marks", {"class_name": "7 A", "subject": "History"})

    def test_normal_week_lists_own_lessons(self):
        week = self.records.run("my_lessons", {})["normal_week"]
        self.assertTrue(all(set(row) == {"weekday", "period", "time", "class", "subject"} for row in week))


class PlatformControlTests(AiCase):
    def test_platform_user_sets_the_limit_and_it_is_audited(self):
        boss, _device = platform_user("super", User.Role.PLATFORM_SUPERUSER)
        self.client.force_login(boss)
        self.client.defaults["HTTP_HOST"] = "admin.localhost"
        url = reverse("platform_school_edit", args=[self.school.pk])
        data = {"name": self.school.name, "notes": "", "grace_days": "14"}
        self.assertEqual(self.client.post(url, {**data, "ai_monthly_questions": "2000"}).status_code, 302)
        page = self.client.get(reverse("platform_school", args=[self.school.pk]))
        self.assertContains(page, "up to 2,000 questions a month")
        self.assertEqual(self.client.post(url, data).status_code, 302)  # left blank: unchanged
        self.assertEqual(SchoolSettings.objects.get(school=self.school).ai_monthly_questions, 2000)

    def test_needs_a_privacy_notice_and_a_platform_user(self):
        with self.assertRaises(PermissionDenied):
            set_ai_limit(actor=self.admin, school=self.school, questions=5, source="panel")
        other = open_school("New School", "newschool")
        boss, _device = platform_user("super", User.Role.PLATFORM_SUPERUSER)
        with self.assertRaises(PlatformError):  # no notice at all
            set_ai_limit(actor=boss, school=other, questions=5, source="panel")
        with tenant_context(other):
            old = PrivacyNotice.objects.create(school=other, version="1", title="Old", body="Not used yet")
            publish_notice(school=other, notice=old, actor=boss)
        with self.assertRaises(PlatformError):  # parents were never told about the AI company
            set_ai_limit(actor=boss, school=other, questions=5, source="panel")

    def test_old_built_in_notice_is_replaced_and_copying_twice_is_safe(self):
        PrivacyNotice.objects.filter(pk=self.notice.pk).update(version="1.0-draft")
        PlatformPrivacyNoticeDraft.objects.update(version="1.0-draft", body="Not used yet")
        first = copy_draft_to_school(school=self.school, actor=self.admin)
        self.assertIn("Anthropic", first.body)
        self.assertEqual(copy_draft_to_school(school=self.school, actor=self.admin).pk, first.pk)
        PlatformPrivacyNoticeDraft.objects.filter(is_current=True).update(version="lawyer-1", body="Theirs")
        self.assertEqual(copy_draft_to_school(school=self.school, actor=self.admin).body, "Theirs")
