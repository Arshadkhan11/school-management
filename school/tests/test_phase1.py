from datetime import timedelta
import html
import secrets

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from school.models import ParentLink, School, Section, Student, Teacher, User
from school.seed import reset_demo, seed_demo
from school.tenancy import tenant_context

# Throwaway password for tests only. Never used as a shared demo credential.
PASSWORD = f"T-{secrets.token_urlsafe(18)}"  # new on every run


def open_school(name="Sample School", slug="sample"):
    return School.objects.create(
        name=name,
        slug=slug,
        status=School.Status.ACTIVE,
        paid_until=timezone.localdate() + timedelta(days=90),
        grace_days=14,
    )


def make_user(school, name, email, role, username=None):
    if username is None:
        username = email.split("@")[0].replace(".", "")[:40]
    user = User(
        school=school,
        full_name=name,
        email=email,
        role=role,
        username=username,
        must_change_password=False,
    )
    user.set_password(PASSWORD)
    user.save()
    return user


def make_teacher(school, name, email, code):
    user = make_user(school, name, email, User.Role.TEACHER)
    return Teacher.objects.create(user=user, school=school, employee_code=code, phone="9000000999")


def make_section(school, grade, name, teacher=None):
    return Section.objects.create(school=school, grade=grade, name=name, class_teacher=teacher)


def make_student(school, section, name, admission, roll="1"):
    return Student.objects.create(
        school=school,
        section=section,
        full_name=name,
        admission_number=admission,
        roll_number=roll,
        guardian_name="Guardian",
        guardian_phone="9000000888",
    )


class OfficeCase(TestCase):
    def assertPageContains(self, response, needle, status_code=200):
        self.assertEqual(response.status_code, status_code)
        self.assertIn(needle, html.unescape(response.content.decode()))

    def setUp(self):
        self.school = open_school()
        self._tenant = tenant_context(self.school)
        self._tenant.__enter__()
        self.addCleanup(self._tenant.__exit__, None, None, None)
        self.client.defaults["HTTP_HOST"] = "sample.localhost"
        self.admin = make_user(self.school, "Aditi Sharma", "aditi.sharma@sampleschool.edu.in", User.Role.ADMIN)
        self.client.force_login(self.admin)

    def section(self, grade="6", name="A", teacher=None):
        return make_section(self.school, grade, name, teacher)


class AccessTests(OfficeCase):
    def test_anonymous_pages_ask_for_sign_in(self):
        self.client.logout()
        response = self.client.get(reverse("home"))
        self.assertRedirects(response, "/login/?next=/")
        self.assertRedirects(self.client.get(reverse("students")), "/login/?next=/students/")

    def test_wrong_password_is_plain(self):
        self.client.logout()
        response = self.client.post(
            reverse("login"),
            {"username": self.admin.username, "password": "not-the-password"},
        )
        self.assertContains(response, "That username or password is not right. Try again.")

    def test_blank_sign_in_names_the_fields(self):
        self.client.logout()
        response = self.client.post(reverse("login"), {"username": "", "password": ""})
        self.assertContains(response, "Enter your username.")
        self.assertContains(response, "Enter your password.")

    def test_sign_in_page_hides_demo_credentials_by_default(self):
        self.client.logout()
        response = self.client.get(reverse("login"))
        self.assertNotContains(response, "A184220")
        self.assertNotContains(response, "T184220")
        self.assertNotContains(response, "Sample school logins")
        self.assertNotContains(response, PASSWORD)
        self.assertNotIn("".join(("Demo-", "school-", "2026")), response.content.decode())

    def test_logout_is_post_only(self):
        self.assertEqual(self.client.get(reverse("logout")).status_code, 405)
        response = self.client.post(reverse("logout"))
        self.assertRedirects(response, reverse("login"))

    def test_parent_and_teacher_cannot_open_the_office_roll_or_styleguide(self):
        teacher = make_teacher(self.school, "Ananya Iyer", "ananya.iyer@sampleschool.edu.in", "T-101")
        parent = make_user(self.school, "Meera Kulkarni", "meera.kulkarni@sampleschool.edu.in", User.Role.PARENT)
        for user in (teacher.user, parent):
            self.client.force_login(user)
            for url in ("students", "teachers", "sections", "parents", "styleguide", "reports"):
                response = self.client.get(reverse(url))
                self.assertEqual(response.status_code, 403, url)
                self.assertContains(response, "You do not have access to that page.", status_code=403)

    def test_each_role_can_open_its_later_pages(self):
        teacher = make_teacher(self.school, "Ananya Iyer", "ananya.iyer@sampleschool.edu.in", "T-101")
        parent = make_user(self.school, "Meera Kulkarni", "meera.kulkarni@sampleschool.edu.in", User.Role.PARENT)
        self.assertEqual(self.client.get(reverse("attendance")).status_code, 200)
        self.client.force_login(teacher.user)
        # Teachers are redirected from the hub to their own week view.
        self.assertRedirects(self.client.get(reverse("timetable")), reverse("timetable_mine"))
        self.assertEqual(self.client.get(reverse("substitutions")).status_code, 200)
        self.client.force_login(parent)
        # Parents land on the report-card list (results hub redirects).
        self.assertRedirects(self.client.get(reverse("results")), reverse("marks_parent"))
        self.assertEqual(self.client.get(reverse("marks_parent")).status_code, 200)
        self.assertEqual(self.client.get(reverse("substitutions")).status_code, 403)

    def test_other_school_records_are_hidden(self):
        other = open_school("Other School", "other")
        with tenant_context(other):
            section = make_section(other, "6", "A")
            student = make_student(other, section, "Hidden Child", "OTH-1")
        self.assertEqual(self.client.get(reverse("student_edit", args=[student.pk])).status_code, 404)


class DashboardTests(OfficeCase):
    def test_admin_dashboard_uses_real_counts_and_no_fake_numbers(self):
        teacher = make_teacher(self.school, "Ananya Iyer", "ananya.iyer@sampleschool.edu.in", "T-101")
        section = self.section(teacher=teacher)
        make_student(self.school, section, "Aisha Rahman", "SS-1")
        response = self.client.get(reverse("home"))
        self.assertContains(response, "Aditi")
        self.assertContains(response, "Sample School")
        self.assertEqual(response.context["student_count"], 1)
        self.assertEqual(response.context["teacher_count"], 1)
        self.assertEqual(response.context["section_count"], 1)
        self.assertEqual(response.context["pending_count"], 1)
        self.assertEqual(response.content.decode().count("stat-value"), 4)
        self.assertNotContains(response, "Available in a later phase")
        self.assertContains(response, "1 class has not sent attendance today")
        self.assertContains(response, "1 class has no timetable")
        self.assertNotContains(response, "1,248")
        self.assertNotContains(response, "classes pending")
        self.assertNotContains(response, "teacher clash")
        self.assertContains(response, "<svg")

    def test_teacher_dashboard_counts_only_their_classes(self):
        ananya = make_teacher(self.school, "Ananya Iyer", "ananya.iyer@sampleschool.edu.in", "T-101")
        rohan = make_teacher(self.school, "Rohan Mehta", "rohan.mehta@sampleschool.edu.in", "T-102")
        own = self.section(teacher=ananya)
        other = self.section(grade="6", name="B", teacher=rohan)
        make_student(self.school, own, "Aisha Rahman", "SS-1", "1")
        make_student(self.school, own, "Vihaan Shah", "SS-2", "2")
        make_student(self.school, other, "Kabir Malhotra", "SS-3", "1")
        self.client.force_login(ananya.user)
        response = self.client.get(reverse("home"))
        self.assertEqual(response.context["section_count"], 1)
        self.assertEqual(response.context["student_count"], 2)
        self.assertEqual(response.context["pending_count"], 1)
        self.assertEqual(response.content.decode().count("stat-value"), 3)
        self.assertNotContains(response, "Kabir")
        self.assertNotContains(response, reverse("students"))
        self.assertNotContains(response, "Styleguide")
        roll = self.client.get(reverse("my_class", args=[own.pk]))
        self.assertContains(roll, "Aisha Rahman")
        self.assertNotContains(roll, "Kabir")
        self.assertEqual(self.client.get(reverse("my_class", args=[other.pk])).status_code, 404)

    def test_parent_sees_only_their_child(self):
        section = self.section()
        aisha = make_student(self.school, section, "Aisha Rahman", "SS-1", "1")
        kabir = make_student(self.school, section, "Kabir Malhotra", "SS-2", "2")
        meera = make_user(self.school, "Meera Kulkarni", "meera.kulkarni@sampleschool.edu.in", User.Role.PARENT)
        rahul = make_user(self.school, "Rahul Gupta", "rahul.gupta@sampleschool.edu.in", User.Role.PARENT)
        ParentLink.objects.create(parent=meera, student=aisha)
        ParentLink.objects.create(parent=rahul, student=aisha)
        ParentLink.objects.create(parent=rahul, student=kabir)
        self.client.force_login(meera)
        response = self.client.get(reverse("home"))
        self.assertContains(response, "Aisha Rahman")
        self.assertNotContains(response, "Kabir")
        self.assertEqual(response.content.decode().count("stat-value"), 0)
        self.assertNotContains(response, "Available in a later phase")
        self.assertContains(response, "Today's lessons")
        self.assertEqual(self.client.get(reverse("home") + f"?child={kabir.pk}").status_code, 403)
        self.client.force_login(rahul)
        switched = self.client.get(reverse("home") + f"?child={kabir.pk}")
        self.assertContains(switched, "Kabir Malhotra")
        self.assertContains(switched, "Aisha Rahman")

    def test_parent_with_no_child_gets_a_clear_empty_state(self):
        parent = make_user(self.school, "No Child", "none@sampleschool.edu.in", User.Role.PARENT)
        self.client.force_login(parent)
        response = self.client.get(reverse("home"))
        self.assertContains(response, "No child is linked to this login yet")

    def test_later_page_has_no_made_up_count(self):
        response = self.client.get(reverse("reports"))
        self.assertContains(response, "Available in a later phase")
        self.assertNotContains(response, "stat-value")

    def test_seeded_school_matches_the_roll(self):
        reset_demo()
        seed_demo()
        sunrise = School.objects.get(slug="sunrise")
        self.client.defaults["HTTP_HOST"] = "sunrise.localhost"
        with tenant_context(sunrise):
            self.assertEqual(Student.objects.count(), 24)
            self.assertEqual(Teacher.objects.count(), 6)
            self.assertEqual(Section.objects.count(), 6)
        admin = get_user_model().objects.get(school=sunrise, email="aditi.sharma@sampleschool.edu.in")
        self.client.force_login(admin)
        response = self.client.get(reverse("home"))
        self.assertEqual(response.context["student_count"], 24)
        self.assertEqual(response.context["teacher_count"], 6)
        self.assertEqual(response.context["section_count"], 6)
        teacher = get_user_model().objects.get(email="ananya.iyer@sampleschool.edu.in")
        self.client.force_login(teacher)
        taught = self.client.get(reverse("home"))
        self.assertEqual(taught.context["section_count"], 1)
        self.assertEqual(taught.context["student_count"], 4)
        parent = get_user_model().objects.get(email="meera.kulkarni@sampleschool.edu.in")
        self.client.force_login(parent)
        self.assertContains(self.client.get(reverse("home")), "Aisha Rahman")


class PeopleTests(OfficeCase):
    def test_student_form_names_each_missing_field(self):
        self.section()
        response = self.client.post(reverse("student_create"), {})
        self.assertPageContains(response, "Enter the student's full name.")
        self.assertContains(response, "Enter the admission number.")
        self.assertContains(response, "Choose a section.")
        self.assertContains(response, "Enter the roll number.")
        self.assertContains(response, "Please fix the highlighted fields.")

    def test_duplicate_admission_number_and_roll_are_rejected(self):
        section = self.section()
        make_student(self.school, section, "Aisha Rahman", "SS-1", "1")
        response = self.client.post(
            reverse("student_create"),
            {
                "full_name": "New Child",
                "admission_number": "ss-1",
                "section": section.pk,
                "roll_number": "1",
                "guardian_name": "",
                "guardian_phone": "123",
            },
        )
        self.assertContains(response, "This admission number is already used.")
        self.assertContains(response, "This roll number is already used in that section.")
        self.assertContains(response, "Enter a phone number with at least 10 digits.")

    def test_adding_a_student_changes_the_dashboard_count(self):
        section = self.section()
        response = self.client.post(
            reverse("student_create"),
            {
                "full_name": "Aisha Rahman",
                "admission_number": "SS-1",
                "section": section.pk,
                "roll_number": "1",
                "guardian_name": "Meera Kulkarni",
                "guardian_phone": "9000000201",
            },
            follow=True,
        )
        self.assertContains(response, "Aisha Rahman was added to the roll.")
        home = self.client.get(reverse("home"))
        self.assertEqual(home.context["student_count"], 1)

    def test_search_filters_the_roll_with_and_without_htmx(self):
        section = self.section()
        make_student(self.school, section, "Aisha Rahman", "SS-1", "1")
        make_student(self.school, section, "Kabir Malhotra", "SS-2", "2")
        for extra in ({}, {"HTTP_HX_REQUEST": "true"}):
            response = self.client.get(reverse("students") + "?q=Aisha", **extra)
            self.assertContains(response, "Aisha Rahman")
            self.assertNotContains(response, "Kabir")
        partial = self.client.get(reverse("students") + "?q=Aisha", HTTP_HX_REQUEST="true")
        self.assertNotContains(partial, "<html")

    def test_cannot_archive_a_section_with_an_open_register(self):
        from datetime import time

        from school.models import SchoolSettings
        from workflow.models import WorkItem
        from workflow.services import create_item

        SchoolSettings.objects.get_or_create(
            school=self.school, defaults={"attendance_edit_cutoff": time(11, 0)}
        )
        teacher = make_teacher(self.school, "Ananya Iyer", "ananya.iyer@sampleschool.edu.in", "T-101")
        section = self.section(teacher=teacher)
        make_student(self.school, section, "Aisha Rahman", "SS-1")
        create_item(
            actor=self.admin,
            owner=teacher.user,
            school=self.school,
            kind=WorkItem.Kind.ATTENDANCE,
            title=f"{section.label} open",
            section=section,
            day=timezone.localdate(),
        )
        response = self.client.post(reverse("section_archive", args=[section.pk]), follow=True)
        self.assertContains(response, "open register")
        section.refresh_from_db()
        self.assertIsNone(section.archived_at)

    def test_cannot_archive_a_class_teacher_until_the_section_is_reassigned(self):
        teacher = make_teacher(self.school, "Ananya Iyer", "ananya.iyer@sampleschool.edu.in", "T-101")
        self.section(teacher=teacher)
        response = self.client.get(reverse("teacher_archive", args=[teacher.pk]))
        self.assertContains(response, "Choose someone else")
        self.assertNotContains(response, "btn-danger")
        posted = self.client.post(reverse("teacher_archive", args=[teacher.pk]), follow=True)
        self.assertTrue(Teacher.objects.filter(pk=teacher.pk, archived_at__isnull=True).exists())
        self.assertContains(posted, "still a class teacher")

    def test_parent_login_needs_a_child(self):
        response = self.client.get(reverse("parent_create"))
        self.assertContains(response, "Add a student first")

    def test_settings_rename_the_school_and_keep_teachers_from_doing_it(self):
        response = self.client.post(
            reverse("settings"),
            {
                "full_name": "Aditi Sharma",
                "school_name": "North Ridge School",
                "password": "",
                "password_confirm": "",
            },
            follow=True,
        )
        self.assertContains(response, "Settings saved.")
        self.assertContains(response, "North Ridge School")
        teacher = make_teacher(self.school, "Ananya Iyer", "ananya.iyer@sampleschool.edu.in", "T-101")
        self.client.force_login(teacher.user)
        page = self.client.get(reverse("settings"))
        self.assertNotContains(page, "School name")
        self.client.post(
            reverse("settings"),
            {
                "full_name": "Ananya Iyer",
                "school_name": "Hacked School",
                "password": "",
                "password_confirm": "",
            },
        )
        self.school.refresh_from_db()
        self.assertEqual(self.school.name, "North Ridge School")

    def test_short_new_password_is_rejected(self):
        response = self.client.post(
            reverse("settings"),
            {
                "full_name": "Aditi Sharma",
                "school_name": "Sample School",
                "password": "short",
                "password_confirm": "short",
            },
        )
        self.assertContains(response, "at least 10 characters")


class AttendanceTests(OfficeCase):
    def test_teacher_sends_today_and_parent_sees_only_their_child(self):
        ananya = make_teacher(self.school, "Ananya Iyer", "ananya.iyer@sampleschool.edu.in", "T-101")
        rohan = make_teacher(self.school, "Rohan Mehta", "rohan.mehta@sampleschool.edu.in", "T-102")
        own = self.section(teacher=ananya)
        other = self.section(grade="6", name="B", teacher=rohan)
        aisha = make_student(self.school, own, "Aisha Rahman", "SS-1", "1")
        vihaan = make_student(self.school, own, "Vihaan Shah", "SS-2", "2")
        make_student(self.school, other, "Kabir Malhotra", "SS-3", "1")
        meera = make_user(self.school, "Meera Kulkarni", "meera.kulkarni@sampleschool.edu.in", User.Role.PARENT)
        ParentLink.objects.create(parent=meera, student=aisha)

        self.client.force_login(ananya.user)
        page = self.client.get(reverse("attendance"))
        self.assertContains(page, "Aisha Rahman")
        self.assertContains(page, "Submit today's attendance")
        self.assertNotContains(page, "Kabir")
        missing = self.client.post(
            reverse("attendance_section", args=[own.pk]),
            {"action": "submit"},
        )
        self.assertContains(missing, "Choose Present, Absent, Late, or On leave for every student.")
        saved = self.client.post(
            reverse("attendance_section", args=[own.pk]),
            {
                "action": "submit",
                f"status-{aisha.pk}": "present",
                f"status-{vihaan.pk}": "absent",
            },
            follow=True,
        )
        self.assertContains(saved, "Attendance for Class 6 A is saved.")
        self.assertContains(saved, "1 present, 1 absent, 0 late")
        self.assertEqual(self.client.get(reverse("attendance_section", args=[other.pk])).status_code, 404)

        self.client.force_login(self.admin)
        office = self.client.get(reverse("attendance"))
        self.assertContains(office, "Submitted (live)")
        self.assertContains(office, "Not started")
        home = self.client.get(reverse("home"))
        self.assertEqual(home.context["pending_count"], 1)

        self.client.force_login(meera)
        parent = self.client.get(reverse("attendance"))
        self.assertContains(parent, "Present")
        self.assertNotContains(parent, "Vihaan")
        self.assertNotContains(parent, "Kabir")
        self.assertEqual(self.client.post(reverse("attendance_section", args=[own.pk])).status_code, 403)

    def test_admin_cannot_overwrite_a_class_teacher_register(self):
        from workflow.models import WorkItem

        ananya = make_teacher(self.school, "Ananya Iyer", "ananya.iyer@sampleschool.edu.in", "T-101")
        section = self.section(teacher=ananya)
        student = make_student(self.school, section, "Aisha Rahman", "SS-1", "1")
        response = self.client.post(
            reverse("attendance_section", args=[section.pk]),
            {"action": "submit", f"status-{student.pk}": "present"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            WorkItem.objects.filter(kind=WorkItem.Kind.ATTENDANCE, section=section).count(),
            0,
        )

    def test_admin_can_send_attendance_when_no_class_teacher_is_assigned(self):
        section = self.section()
        student = make_student(self.school, section, "Aisha Rahman", "SS-1", "1")
        response = self.client.post(
            reverse("attendance_section", args=[section.pk]),
            {"action": "submit", f"status-{student.pk}": "late"},
            follow=True,
        )
        self.assertContains(response, "Attendance for Class 6 A is saved.")
        self.assertContains(response, "Late")
        home = self.client.get(reverse("home"))
        self.assertEqual(home.context["pending_count"], 0)


@override_settings(DEBUG=True)
class StyleguideTests(OfficeCase):
    def test_admin_can_see_every_component(self):
        response = self.client.get(reverse("styleguide"))
        self.assertContains(response, "Primary action")
        self.assertContains(response, "Secondary action")
        self.assertContains(response, "Danger action")
        self.assertContains(response, "Needs attention")
        self.assertContains(response, "Later phase")
        self.assertContains(response, "Available in a later phase")
        self.assertPageContains(response, "Enter the student's full name.")
        self.assertContains(response, "Example pupil 12")
        self.assertContains(response, "Admission number")

    def test_sample_form_returns_errors_without_saving(self):
        response = self.client.post(
            reverse("styleguide_form"),
            {"full_name": "", "section": "", "note": ""},
            HTTP_HX_REQUEST="true",
        )
        self.assertPageContains(response, "Enter the student's full name.")
        self.assertContains(response, "Choose a section.")
        self.assertNotContains(response, "<html")
        self.assertEqual(Student.objects.count(), 0)
        ok = self.client.post(
            reverse("styleguide_form"),
            {"full_name": "Aisha Rahman", "section": "6A", "note": ""},
            HTTP_HX_REQUEST="true",
        )
        self.assertContains(ok, "Nothing was saved.")
        self.assertEqual(Student.objects.count(), 0)


class StylesheetTests(TestCase):
    def test_built_css_keeps_the_brand_colours_and_fonts(self):
        css = (settings.BASE_DIR / "static" / "css" / "app.css").read_text(encoding="utf-8").lower()
        for token in (
            "#f7f3ec",
            "#0a233f",
            "#f47221",
            "#dc6414",
            "raleway",
            "dm sans",
            "sticky",
            "btn-primary",
            "btn-danger",
            "chip-ready",
            "banner-error",
            "field-input-error",
        ):
            self.assertIn(token, css)

    @override_settings(DEBUG=False)
    def test_unknown_page_uses_our_not_found_screen(self):
        response = self.client.get("/this-page-is-not-real/")
        self.assertEqual(response.status_code, 404)
        self.assertContains(response, "That page is not here.", status_code=404)
