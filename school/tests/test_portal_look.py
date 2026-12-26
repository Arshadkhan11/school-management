"""The grouped side menu, the office home page, and the team's list of schools."""

from datetime import timedelta

from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from school.models import School, User
from school.navigation import CATALOG, GROUPED_FROM, GROUPS, _grouped
from school.templatetags.school_tags import initials
from school.tenancy import tenant_context
from school.tests.test_phase1 import make_section, make_student, make_user
from school.tests.test_phase2b import PhaseCase, platform_user


class MenuTests(PhaseCase):
    def test_grouping_never_loses_or_repeats_a_page(self):
        known = {name for _heading, names in GROUPS for name in names}
        for role, catalog in CATALOG.items():
            names = [item.url_name for item in catalog]
            grouped = _grouped([{"url_name": name} for name in names])
            self.assertCountEqual([item["url_name"] for item in grouped], names, role)
            if len(names) >= GROUPED_FROM:
                self.assertLessEqual(set(names), known, role)

    def test_only_the_office_gets_the_student_search(self):
        self.assertContains(self.client.get(reverse("home")), 'id="top-q"')
        parent = make_user(self.school, "Meera", "meera@sunrise.test", User.Role.PARENT, "P1")
        self.client.force_login(parent)
        self.assertNotContains(self.client.get(reverse("home")), 'id="top-q"')

    def test_initials(self):
        self.assertEqual(initials("Aditi Sharma"), "AS")
        self.assertEqual(initials("<a href='/x'>Asha</a>"), "A")
        self.assertEqual(initials("Joseph Paul D'Souza"), "JD")
        self.assertEqual(initials(""), "")


class OfficeHomeTests(PhaseCase):
    def test_home_shows_only_this_schools_classes(self):
        section = make_section(self.school, "6", "A")
        make_student(self.school, section, "Aisha Rahman", "S-1")
        with tenant_context(self.other):
            other = make_section(self.other, "9", "Z")
        page = self.client.get(reverse("home"))
        self.assertContains(page, "Attendance today")
        self.assertEqual([row["section"].pk for row in page.context["rows"]], [section.pk])
        self.assertNotContains(page, other.label)

    def test_names_are_escaped_beside_the_badge(self):
        section = make_section(self.school, "6", "A")
        make_student(self.school, section, "<b>Asha</b>", "S-1")
        page = self.client.get(reverse("students"))
        self.assertNotContains(page, "<b>Asha</b>")
        self.assertContains(page, "&lt;b&gt;Asha&lt;/b&gt;")


@override_settings(REQUIRE_OTP=False)
class TeamSchoolListTests(PhaseCase):
    def setUp(self):
        super().setUp()
        today = timezone.localdate()
        School.objects.exclude(pk=self.school.pk).delete()
        self.school.status, self.school.paid_until = School.Status.ACTIVE, today + timedelta(days=200)
        self.school.save()
        for name, slug, status, trial, paid in (
            ("Green Valley", "greenvalley", School.Status.TRIAL, today + timedelta(days=5), None),
            ("Little Oaks", "littleoaks", School.Status.TRIAL, today + timedelta(days=40), None),
            ("Delta Public", "delta", School.Status.ACTIVE, None, today - timedelta(days=3)),
            ("Hilltop", "hilltop", School.Status.SUSPENDED, None, today - timedelta(days=90)),
        ):
            School.objects.create(name=name, slug=slug, status=status, trial_ends_at=trial, paid_until=paid)
        user, _device = platform_user("super", User.Role.PLATFORM_SUPERUSER)
        self.panel = Client(HTTP_HOST="admin.localhost")
        self.panel.force_login(user)

    def names(self, **query):
        page = self.panel.get(reverse("platform_schools"), query)
        self.assertEqual(page.status_code, 200)
        return [row["school"].slug for row in page.context["schools"]]

    def test_counts_filters_and_search(self):
        page = self.panel.get(reverse("platform_schools"))
        self.assertEqual(
            {tile["key"]: tile["count"] for tile in page.context["tiles"]},
            {"all": 5, "trial": 2, "active": 2, "ending": 2, "stopped": 1},
        )
        self.assertContains(page, "Past due")
        self.assertEqual(self.names(status="ending"), ["delta", "greenvalley"])
        self.assertEqual(self.names(status="stopped"), ["hilltop"])
        self.assertEqual(self.names(q="OAKS"), ["littleoaks"])
        self.assertEqual(self.names(status="active", q="oaks"), [])
        self.assertEqual(len(self.names(status="nonsense")), 5)

    def test_school_staff_cannot_open_it(self):
        self.panel.force_login(self.admin)
        self.assertEqual(self.panel.get(reverse("platform_schools")).status_code, 403)
