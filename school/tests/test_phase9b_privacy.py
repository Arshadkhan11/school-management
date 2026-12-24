"""Phase 9b: privacy notice, parent consent gate, office CSV, brand settings."""

from __future__ import annotations

from django.test import Client, override_settings
from django.urls import reverse

from school.models import (
    ConsentPurpose,
    ConsentRecord,
    ParentLink,
    PrivacyNotice,
    SchoolAuditEvent,
    User,
)
from school.privacy import (
    copy_draft_to_school,
    ensure_platform_draft,
    mask_ip,
    parent_needs_consent,
    publish_notice,
    record_consent_batch,
)
from school.tenancy import tenant_context
from school.tests.test_phase1 import PASSWORD, make_section, make_student, make_user, open_school
from school.tests.test_phase2b import PhaseCase
from school.people_services import neutralize_csv_cell


class BrandSettingsTests(PhaseCase):
    @override_settings(
        BRAND_NAME="Pilot Brand",
        SUPPORT_EMAIL="help@pilot.test",
        SUPPORT_HOURS="09:00–17:00",
        LEGAL_ENTITY="Pilot Legal Entity",
    )
    def test_footer_and_title_use_brand_settings(self):
        response = self.client.get(reverse("home"))
        self.assertContains(response, "Pilot Brand")
        self.assertContains(response, "help@pilot.test")
        self.assertContains(response, "Pilot Legal Entity")
        self.assertNotContains(response, "Karobapaar")


class MaskIpTests(PhaseCase):
    def test_masks_last_octet_and_hextet(self):
        self.assertEqual(mask_ip("203.0.113.45"), "203.0.113.0")
        self.assertTrue(mask_ip("2001:db8::1").endswith(":0000"))
        self.assertEqual(mask_ip(""), "")


class ConsentGateTests(PhaseCase):
    def setUp(self):
        super().setUp()
        self.section = make_section(self.school, "6", "A")
        self.child = make_student(self.school, self.section, "Aisha", "ADM-9b-1")
        self.parent = make_user(
            self.school, "Meera", "meera@sunrise.test", User.Role.PARENT, "P9b1"
        )
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.child)
        ensure_platform_draft()
        with tenant_context(self.school):
            notice = copy_draft_to_school(school=self.school, actor=self.admin)
            self.notice = publish_notice(school=self.school, notice=notice, actor=self.admin)

    def test_parent_blocked_until_required_consent(self):
        self.assertTrue(parent_needs_consent(self.parent))
        client = Client(HTTP_HOST="sunrise.localhost")
        client.force_login(self.parent)
        response = client.get(reverse("home"))
        self.assertRedirects(response, reverse("consent_gate"))
        gate = client.get(reverse("consent_gate"))
        self.assertContains(gate, "DRAFT")
        self.assertContains(gate, "Core school service")
        post = client.post(
            reverse("consent_gate"),
            {"core": "on", "confirm": "on"},
        )
        self.assertRedirects(post, reverse("home"))
        self.assertFalse(parent_needs_consent(self.parent))
        row = ConsentRecord.objects.get(
            parent=self.parent, student=self.child, purpose=ConsentPurpose.CORE_SCHOOL_SERVICE
        )
        self.assertEqual(row.decision, ConsentRecord.Decision.GRANTED)
        self.assertTrue(row.given_by_parent_guardian)
        self.assertEqual(
            SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.CONSENT_GRANT).count(),
            1,
        )

    def test_optional_defaults_off_and_withdraw_is_append_only(self):
        record_consent_batch(
            school=self.school,
            parent=self.parent,
            notice=self.notice,
            decisions={
                ConsentPurpose.CORE_SCHOOL_SERVICE: True,
                ConsentPurpose.WHATSAPP_UPDATES: True,
            },
            source_ip="198.51.100.77",
        )
        whatsapp = ConsentRecord.objects.filter(
            purpose=ConsentPurpose.WHATSAPP_UPDATES
        ).order_by("pk")
        self.assertEqual(whatsapp.count(), 1)
        self.assertEqual(whatsapp.first().source_ip_masked, "198.51.100.0")
        record_consent_batch(
            school=self.school,
            parent=self.parent,
            notice=self.notice,
            decisions={ConsentPurpose.WHATSAPP_UPDATES: False},
            source_ip="198.51.100.77",
        )
        self.assertEqual(ConsentRecord.objects.filter(purpose=ConsentPurpose.WHATSAPP_UPDATES).count(), 2)
        latest = ConsentRecord.objects.filter(purpose=ConsentPurpose.WHATSAPP_UPDATES).order_by("-pk").first()
        self.assertEqual(latest.decision, ConsentRecord.Decision.WITHDRAWN)

    def test_new_notice_version_requires_consent_again(self):
        record_consent_batch(
            school=self.school,
            parent=self.parent,
            notice=self.notice,
            decisions={ConsentPurpose.CORE_SCHOOL_SERVICE: True},
            source_ip="10.0.0.1",
        )
        self.assertFalse(parent_needs_consent(self.parent))
        with tenant_context(self.school):
            next_notice = PrivacyNotice.objects.create(
                school=self.school,
                version="next-draft",
                language="en",
                title="Updated",
                body="DRAFT body",
                status=PrivacyNotice.Status.DRAFT,
            )
            publish_notice(school=self.school, notice=next_notice, actor=self.admin)
        self.assertTrue(parent_needs_consent(self.parent))


class ConsentOfficeCsvTests(PhaseCase):
    def setUp(self):
        super().setUp()
        self.section = make_section(self.school, "6", "A")
        self.child = make_student(self.school, self.section, "Aisha", "ADM-csv")
        self.parent = make_user(
            self.school, "Meera", "meera-csv@sunrise.test", User.Role.PARENT, "Pcsv"
        )
        ParentLink.objects.create(school=self.school, parent=self.parent, student=self.child)
        ensure_platform_draft()
        with tenant_context(self.school):
            notice = copy_draft_to_school(school=self.school, actor=self.admin)
            publish_notice(school=self.school, notice=notice, actor=self.admin)

    def test_csv_is_injection_safe_and_audited(self):
        self.child.full_name = "=cmd|evil"
        self.child.save(update_fields=["full_name"])
        response = self.client.get(reverse("consent_office_csv"), {"section": self.section.pk})
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn(neutralize_csv_cell("=cmd|evil"), body)
        self.assertTrue(
            SchoolAuditEvent.objects.filter(action=SchoolAuditEvent.Action.CONSENT_EXPORT).exists()
        )

    def test_teacher_refused(self):
        teacher = make_user(
            self.school, "Teach", "t@sunrise.test", User.Role.TEACHER, "Tcsv"
        )
        client = Client(HTTP_HOST="sunrise.localhost")
        client.force_login(teacher)
        response = client.get(reverse("consent_office"), {"section": self.section.pk})
        self.assertIn(response.status_code, (403, 302))
