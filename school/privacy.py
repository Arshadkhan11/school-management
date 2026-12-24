"""Privacy notice publish + parent consent (append-only)."""

from __future__ import annotations

import ipaddress

from django.db import transaction
from django.utils import timezone

from school.i18n.privacy import default_notice_body, default_notice_version, strings
from school.models import (
    REQUIRED_CONSENT_PURPOSES,
    ConsentPurpose,
    ConsentRecord,
    ParentLink,
    PrivacyNotice,
    PlatformPrivacyNoticeDraft,
    SchoolAuditEvent,
    Student,
    User,
)
from school.calendar import record_school_audit


class PrivacyError(Exception):
    def __init__(self, message):
        self.message = message
        super().__init__(message)


def mask_ip(raw: str) -> str:
    """Mask the last octet / last hextet. Empty input stays empty."""
    value = (raw or "").strip()
    if not value:
        return ""
    try:
        ip = ipaddress.ip_address(value.split("%")[0])
    except ValueError:
        return ""
    if isinstance(ip, ipaddress.IPv4Address):
        parts = str(ip).split(".")
        parts[-1] = "0"
        return ".".join(parts)
    # IPv6 — zero the last hextet; return exploded form so masking is visible.
    exploded = ip.exploded.split(":")
    exploded[-1] = "0000"
    return ":".join(exploded)


def ensure_platform_draft(*, actor=None, language="en"):
    """Create or return the current platform DRAFT notice text."""
    version = default_notice_version(language)
    drafts = PlatformPrivacyNoticeDraft.objects.filter(is_current=True, language=language)
    current = drafts.first()
    # "1.0-draft" is our first built-in text; anything else was written by hand and stays.
    if current and current.version != "1.0-draft":
        return current
    drafts.update(is_current=False)
    copy = strings(language)
    draft = PlatformPrivacyNoticeDraft.objects.create(
        version=version,
        language=language,
        title=copy["notice_title_default"],
        body=default_notice_body(language),
        is_current=True,
        updated_by=actor if actor and getattr(actor, "is_platform_user", False) else None,
    )
    return draft


@transaction.atomic
def copy_draft_to_school(*, school, actor, language="en") -> PrivacyNotice:
    draft = ensure_platform_draft(actor=actor, language=language)
    # Pressing the button twice reuses the copy instead of failing.
    notice, _created = PrivacyNotice.objects.get_or_create(
        school=school,
        version=draft.version,
        language=language,
        defaults={"title": draft.title, "body": draft.body, "status": PrivacyNotice.Status.DRAFT},
    )
    return notice


@transaction.atomic
def publish_notice(*, school, notice: PrivacyNotice, actor, effective_on=None) -> PrivacyNotice:
    if notice.school_id != school.id:
        raise PrivacyError("That notice belongs to another school.")
    # Archive previous published for same language.
    PrivacyNotice.objects.filter(
        school=school,
        language=notice.language,
        status=PrivacyNotice.Status.PUBLISHED,
    ).update(status=PrivacyNotice.Status.ARCHIVED)
    notice.status = PrivacyNotice.Status.PUBLISHED
    notice.effective_on = effective_on or timezone.localdate()
    notice.published_at = timezone.now()
    notice.save()
    record_school_audit(
        school,
        actor,
        SchoolAuditEvent.Action.PRIVACY_PUBLISH,
        note=f"Published privacy notice {notice.version}",
        new_value={"version": notice.version, "language": notice.language},
    )
    return notice


def current_published_notice(school, language="en"):
    return (
        PrivacyNotice.objects.filter(
            school=school,
            language=language,
            status=PrivacyNotice.Status.PUBLISHED,
        )
        .order_by("-effective_on", "-pk")
        .first()
    )


def latest_decision(school, parent, student, purpose, notice=None):
    qs = ConsentRecord.objects.filter(
        school=school,
        parent=parent,
        student=student,
        purpose=purpose,
    )
    if notice is not None:
        qs = qs.filter(notice=notice)
    return qs.order_by("-at", "-pk").first()


def parent_children(parent):
    return list(
        Student.objects.filter(
            school_id=parent.school_id,
            parent_links__parent=parent,
            archived_at__isnull=True,
            personal_data_purged_at__isnull=True,
        ).distinct()
    )


def parent_needs_consent(parent) -> bool:
    if parent.role != User.Role.PARENT or parent.school_id is None:
        return False
    notice = current_published_notice(parent.school)
    if notice is None:
        return False
    children = parent_children(parent)
    if not children:
        return False
    for child in children:
        for purpose in REQUIRED_CONSENT_PURPOSES:
            row = latest_decision(parent.school, parent, child, purpose, notice=notice)
            if row is None or row.decision != ConsentRecord.Decision.GRANTED:
                return True
    return False


def parent_allows_purpose(parent, student, purpose, *, notice=None) -> bool:
    """True when the latest decision for this purpose on the current notice is granted.

    Optional purposes (WhatsApp, AI) default to off. Callers that would use those
    features must check this before reading or sending child data for that purpose.
    """
    if parent is None or student is None:
        return False
    if parent.school_id is None or parent.school_id != student.school_id:
        return False
    notice = notice or current_published_notice(parent.school)
    if notice is None:
        return False
    row = latest_decision(parent.school, parent, student, purpose, notice=notice)
    return row is not None and row.decision == ConsentRecord.Decision.GRANTED


def ai_features_allowed_for_child(*, parent, student) -> bool:
    """Gate for any AI feature that would use a child's data. Off unless consented."""
    return parent_allows_purpose(parent, student, ConsentPurpose.AI_FEATURES)


def students_allowed_for_ai(school, student_ids) -> set[int]:
    """Children whose records an AI feature may use, when the person asking is not the parent.

    At least one linked parent must have agreed on the current notice, and none may have said no.
    """
    student_ids = list(student_ids)
    notice = current_published_notice(school) if student_ids else None
    if notice is None:
        return set()
    linked = set(
        ParentLink.objects.filter(
            school=school,
            student_id__in=student_ids,
            parent__is_active=True,
            parent__archived_at__isnull=True,
        ).values_list("parent_id", "student_id")
    )
    latest = {}
    for row in ConsentRecord.objects.filter(
        school=school,
        student_id__in=student_ids,
        notice=notice,
        purpose=ConsentPurpose.AI_FEATURES,
    ).order_by("at", "pk"):
        latest[(row.parent_id, row.student_id)] = row.decision
    yes, no = set(), set()
    for (parent_id, student_id), decision in latest.items():
        if (parent_id, student_id) in linked:
            (yes if decision == ConsentRecord.Decision.GRANTED else no).add(student_id)
    return yes - no


@transaction.atomic
def record_consent_batch(
    *,
    school,
    parent,
    notice,
    decisions: dict[str, bool],
    source_ip: str,
    student_ids: list[int] | None = None,
):
    """Record granted/withdrawn for each purpose for each linked child."""
    if parent.role != User.Role.PARENT or parent.school_id != school.id:
        raise PrivacyError("Only a parent at this school can give consent.")
    if notice.school_id != school.id or notice.status != PrivacyNotice.Status.PUBLISHED:
        raise PrivacyError("That privacy notice is not published for this school.")
    children = parent_children(parent)
    if student_ids is not None:
        wanted = set(student_ids)
        children = [c for c in children if c.pk in wanted]
    if not children:
        raise PrivacyError("No children are linked to this parent.")
    masked = mask_ip(source_ip)
    created = []
    for child in children:
        for purpose, granted in decisions.items():
            if purpose not in ConsentPurpose.values:
                raise PrivacyError("Unknown purpose.")
            if purpose in REQUIRED_CONSENT_PURPOSES and not granted:
                raise PrivacyError(
                    "The core school service is required. Contact the school office to stop using the app."
                )
            decision = (
                ConsentRecord.Decision.GRANTED if granted else ConsentRecord.Decision.WITHDRAWN
            )
            row = ConsentRecord.objects.create(
                school=school,
                parent=parent,
                student=child,
                notice=notice,
                purpose=purpose,
                decision=decision,
                how_given=ConsentRecord.HowGiven.IN_APP,
                source_ip_masked=masked,
                given_by_parent_guardian=True,
            )
            created.append(row)
            action = (
                SchoolAuditEvent.Action.CONSENT_GRANT
                if granted
                else SchoolAuditEvent.Action.CONSENT_WITHDRAW
            )
            record_school_audit(
                school,
                parent,
                action,
                note=f"{purpose} for student {child.pk}",
                new_value={
                    "purpose": purpose,
                    "decision": decision,
                    "student_id": child.pk,
                    "notice_version": notice.version,
                },
            )
    return created


def consent_status_for_section(school, section):
    """Counts + list of parents missing required consent for the current notice."""
    notice = current_published_notice(school)
    students = list(
        Student.objects.filter(school=school, section=section, archived_at__isnull=True)
    )
    missing = []
    accepted = 0
    if notice is None:
        return {
            "notice": None,
            "accepted": 0,
            "missing": [],
            "total_students": len(students),
        }
    for student in students:
        links = list(ParentLink.objects.filter(school=school, student=student))
        if not links:
            missing.append({"student": student, "parent": None, "reason": "no_parent"})
            continue
        ok = True
        for link in links:
            for purpose in REQUIRED_CONSENT_PURPOSES:
                row = latest_decision(school, link.parent, student, purpose, notice=notice)
                if row is None or row.decision != ConsentRecord.Decision.GRANTED:
                    ok = False
                    missing.append(
                        {
                            "student": student,
                            "parent": link.parent,
                            "reason": "missing_core",
                        }
                    )
                    break
            if not ok:
                break
        if ok:
            accepted += 1
    return {
        "notice": notice,
        "accepted": accepted,
        "missing": missing,
        "total_students": len(students),
    }
