"""School data export and deletion holds/purges (tech team, audited)."""

from __future__ import annotations

import csv
import io
import secrets
import zipfile
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from school.models import (
    Announcement,
    AttendanceMark,
    ChildDeletionHold,
    ConsentRecord,
    DataExportJob,
    LeaveRequest,
    MarkEntry,
    School,
    SchoolAuditEvent,
    SchoolDeletionHold,
    Section,
    Student,
    Teacher,
    User,
)
from school.calendar import record_school_audit
from school.people_services import neutralize_csv_cell


class DataRightsError(Exception):
    def __init__(self, message):
        self.message = message
        super().__init__(message)


def _require_platform(actor):
    if not getattr(actor, "is_platform_user", False):
        raise PermissionDenied


def _export_root() -> Path:
    root = Path(getattr(settings, "KAROBAPAAR_EXPORT_ROOT", "") or (Path(settings.MEDIA_ROOT) / "exports"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def _csv_bytes(headers, rows) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow([neutralize_csv_cell(cell) for cell in row])
    return buf.getvalue().encode("utf-8")


def _forbidden_headers(headers):
    bad = {"password", "password_hash", "token", "secret", "session", "api_key"}
    return [h for h in headers if h.lower() in bad or "password" in h.lower()]


@transaction.atomic
def request_school_export(*, actor, school: School, request_reference: str) -> DataExportJob:
    from datetime import timedelta

    from karobapaar.platform.models import PlatformAuditEvent
    from school.tenancy import tenant_context

    _require_platform(actor)
    ref = " ".join((request_reference or "").split())
    if len(ref) < 4:
        raise DataRightsError("Enter the school admin's written request reference.")
    ttl = int(getattr(settings, "DATA_EXPORT_TTL_HOURS", 24))
    token = secrets.token_urlsafe(32)
    with tenant_context(school):
        job = DataExportJob.objects.create(
            school=school,
            requested_by=actor,
            request_reference=ref[:200],
            status=DataExportJob.Status.PENDING,
            token=token,
            expires_at=timezone.now() + timedelta(hours=ttl),
        )
        try:
            path = _build_export_zip(school, job)
            job.file_path = str(path)
            job.status = DataExportJob.Status.READY
            job.save(update_fields=["file_path", "status"])
        except Exception as exc:  # noqa: BLE001
            job.status = DataExportJob.Status.FAILED
            job.save(update_fields=["status"])
            raise DataRightsError(f"Export failed: {exc}") from exc
        record_school_audit(
            school,
            actor,
            SchoolAuditEvent.Action.DATA_EXPORT,
            note=f"Export ready (ref {ref})",
            new_value={"job_id": job.pk, "reference": ref},
        )
    PlatformAuditEvent.objects.create(
        actor=actor,
        school=school,
        action="data_export",
        source=PlatformAuditEvent.Source.PANEL,
        payload={"job_id": job.pk, "reference": ref},
    )
    return job


def _build_export_zip(school: School, job: DataExportJob) -> Path:
    from school.tenancy import tenant_context

    out = _export_root() / f"school-{school.slug}-{job.pk}.zip"
    with tenant_context(school), zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        students = Student.objects.filter(school=school).select_related("section")
        headers = [
            "id",
            "full_name",
            "admission_number",
            "roll_number",
            "section",
            "guardian_name",
            "guardian_phone",
            "archived_at",
        ]
        assert not _forbidden_headers(headers)
        zf.writestr(
            "students.csv",
            _csv_bytes(
                headers,
                [
                    (
                        s.pk,
                        s.full_name,
                        s.admission_number,
                        s.roll_number,
                        s.section.label if s.section_id else "",
                        s.guardian_name,
                        s.guardian_phone,
                        s.archived_at,
                    )
                    for s in students
                ],
            ),
        )
        parents = User.objects.filter(school=school, role=User.Role.PARENT)
        zf.writestr(
            "parents.csv",
            _csv_bytes(
                ["id", "username", "full_name", "email", "active"],
                [(p.pk, p.username, p.full_name, p.email, p.is_active) for p in parents],
            ),
        )
        teachers = Teacher.objects.filter(school=school).select_related("user")
        zf.writestr(
            "teachers.csv",
            _csv_bytes(
                ["id", "employee_code", "full_name", "username", "email", "phone"],
                [
                    (
                        t.pk,
                        t.employee_code,
                        t.user.full_name,
                        t.user.username,
                        t.user.email,
                        t.phone,
                    )
                    for t in teachers
                ],
            ),
        )
        sections = Section.objects.filter(school=school)
        zf.writestr(
            "sections.csv",
            _csv_bytes(
                ["id", "grade", "name", "label"],
                [(s.pk, s.grade, s.name, s.label) for s in sections],
            ),
        )
        marks = AttendanceMark.objects.filter(school=school).select_related("student", "work_item")[:50000]
        zf.writestr(
            "attendance.csv",
            _csv_bytes(
                ["id", "student_id", "work_item_id", "status"],
                [(m.pk, m.student_id, m.work_item_id, m.status) for m in marks],
            ),
        )
        leave = LeaveRequest.objects.filter(school=school)
        zf.writestr(
            "leave.csv",
            _csv_bytes(
                ["id", "kind", "status", "student_id", "teacher_id", "from_date", "to_date"],
                [
                    (r.pk, r.kind, r.status, r.student_id, r.teacher_id, r.from_date, r.to_date)
                    for r in leave
                ],
            ),
        )
        anns = Announcement.objects.filter(school=school)
        zf.writestr(
            "announcements.csv",
            _csv_bytes(
                ["id", "title", "status", "publish_at"],
                [(a.pk, a.title, a.status, a.publish_at) for a in anns],
            ),
        )
        consents = ConsentRecord.objects.filter(school=school)
        zf.writestr(
            "consent.csv",
            _csv_bytes(
                [
                    "id",
                    "parent_id",
                    "student_id",
                    "notice_id",
                    "purpose",
                    "decision",
                    "at",
                    "source_ip_masked",
                ],
                [
                    (
                        c.pk,
                        c.parent_id,
                        c.student_id,
                        c.notice_id,
                        c.purpose,
                        c.decision,
                        c.at,
                        c.source_ip_masked,
                    )
                    for c in consents
                ],
            ),
        )
        entries = MarkEntry.objects.filter(school=school).select_related("student", "work_item")[:50000]
        zf.writestr(
            "marks.csv",
            _csv_bytes(
                ["id", "student_id", "work_item_id", "status", "marks"],
                [(e.pk, e.student_id, e.work_item_id, e.status, e.marks) for e in entries],
            ),
        )
    return out


def get_export_for_download(*, actor, token: str) -> DataExportJob:
    _require_platform(actor)
    job = DataExportJob.unscoped.filter(token=token).select_related("school").first()
    if job is None:
        raise DataRightsError("That download link is not valid.")
    if job.expires_at <= timezone.now() or job.status == DataExportJob.Status.EXPIRED:
        job.status = DataExportJob.Status.EXPIRED
        job.save(update_fields=["status"])
        raise DataRightsError("That download link has expired.")
    if job.status != DataExportJob.Status.READY:
        raise DataRightsError("That export is not ready.")
    if job.downloaded_at is not None:
        raise DataRightsError("That one-time download was already used.")
    job.downloaded_at = timezone.now()
    job.save(update_fields=["downloaded_at"])
    return job


@transaction.atomic
def start_child_deletion_hold(*, actor, school, student: Student, request_reference: str) -> ChildDeletionHold:
    from datetime import timedelta

    from school.tenancy import tenant_context

    _require_platform(actor)
    if student.school_id != school.id:
        raise DataRightsError("That student is not in this school.")
    if student.dispute_open:
        raise DataRightsError("There is an open dispute flag. Resolve it before deletion.")
    ref = " ".join((request_reference or "").split())
    if len(ref) < 4:
        raise DataRightsError("Enter the written request reference.")
    days = int(getattr(settings, "DATA_DELETION_HOLD_DAYS", 30))
    with tenant_context(school):
        hold = ChildDeletionHold.objects.create(
            school=school,
            student=student,
            requested_by=actor,
            request_reference=ref[:200],
            hold_until=timezone.now() + timedelta(days=days),
            dispute_open=student.dispute_open,
        )
        student.deletion_hold_until = hold.hold_until
        student.archived_at = student.archived_at or timezone.now()
        student.save(update_fields=["deletion_hold_until", "archived_at"])
        record_school_audit(
            school,
            actor,
            SchoolAuditEvent.Action.CHILD_DELETE_HOLD,
            note=f"Child deletion hold until {hold.hold_until.date()} (ref {ref})",
            new_value={"student_id": student.pk, "hold_id": hold.pk},
        )
    return hold


def _needles_for_child(*, student: Student, parents: list) -> list[str]:
    """Distinctive personal strings to scrub (child name + guardian/parent contacts)."""
    needles = []
    for value in (
        student.full_name,
        student.guardian_name,
        student.guardian_phone,
        student.admission_number,
    ):
        text = (value or "").strip()
        if len(text) >= 3:
            needles.append(text)
    for parent in parents:
        for value in (parent.email, parent.phone, parent.full_name):
            text = (value or "").strip()
            if len(text) >= 3:
                needles.append(text)
    # Deduplicate, longest first so partial overlaps redact cleanly.
    seen = set()
    ordered = []
    for item in sorted(needles, key=len, reverse=True):
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            ordered.append(item)
    return ordered


def _text_has_needle(value, needles: list[str]) -> bool:
    if value is None:
        return False
    if isinstance(value, (dict, list)):
        import json

        blob = json.dumps(value, default=str)
    else:
        blob = str(value)
    lower = blob.casefold()
    return any(n.casefold() in lower for n in needles)


def _redact_text(value: str, needles: list[str], replacement: str) -> str:
    text = value or ""
    for needle in needles:
        if not needle:
            continue
        # Case-insensitive replace.
        idx = text.casefold().find(needle.casefold())
        while idx >= 0:
            text = text[:idx] + replacement + text[idx + len(needle) :]
            idx = text.casefold().find(needle.casefold(), idx + len(replacement))
    return text


def _redact_json(value, needles: list[str], replacement: str):
    if isinstance(value, dict):
        return {k: _redact_json(v, needles, replacement) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_json(v, needles, replacement) for v in value]
    if isinstance(value, str):
        return _redact_text(value, needles, replacement)
    return value


def _force_update(qs, **fields):
    """Bypass append-only queryset guards for data-rights redaction only."""
    from django.db.models.query import QuerySet

    return QuerySet.update(qs, **fields)


def scan_personal_text_hits(*, school, needles: list[str], ignore_user_ids=None):
    """Search Char/Text/Email/JSON fields school-wide for personal needles.

    Returns a list of {table, pk, field, sample}. Parent User.email/phone/full_name
    for ``ignore_user_ids`` (living parent accounts) are skipped as intentional.
    """
    from django.apps import apps
    from django.db import models as dj_models

    ignore_user_ids = set(ignore_user_ids or ())
    hits = []
    text_types = (
        dj_models.CharField,
        dj_models.TextField,
        dj_models.EmailField,
        dj_models.JSONField,
    )
    for model in apps.get_models():
        if model._meta.proxy or model._meta.abstract:
            continue
        fields = [
            f
            for f in model._meta.get_fields()
            if getattr(f, "concrete", False) and isinstance(f, text_types)
        ]
        if not fields:
            continue
        has_school = any(f.name == "school" for f in model._meta.fields)
        try:
            if hasattr(model, "unscoped"):
                qs = model.unscoped.all()
            else:
                qs = model.objects.all()
            if has_school:
                qs = qs.filter(school_id=school.pk)
        except Exception:  # noqa: BLE001
            continue
        field_names = [f.name for f in fields]
        for row in qs.only("pk", *field_names).iterator():
            for field in fields:
                value = getattr(row, field.name, None)
                if not _text_has_needle(value, needles):
                    continue
                # Living parent account contact details are intentional.
                if (
                    model.__name__ == "User"
                    and row.pk in ignore_user_ids
                    and field.name in {"email", "phone", "full_name", "username", "login_id"}
                ):
                    continue
                sample = value if isinstance(value, str) else str(value)
                hits.append(
                    {
                        "table": model._meta.db_table,
                        "model": model.__name__,
                        "pk": row.pk,
                        "field": field.name,
                        "sample": sample[:120],
                    }
                )
    return hits


@transaction.atomic
def purge_child_personal_data(*, actor, hold: ChildDeletionHold) -> ChildDeletionHold:
    _require_platform(actor)
    if hold.status != ChildDeletionHold.Status.HOLD:
        raise DataRightsError("That hold is not open.")
    if hold.dispute_open or hold.student.dispute_open:
        raise DataRightsError("Refuse purge while a dispute flag is set.")
    if timezone.now() < hold.hold_until:
        raise DataRightsError("The 30-day hold is still active.")
    from django.db.models import Q

    from school.models import (
        Announcement,
        Notification,
        NotificationDelivery,
        ParentLink,
        ReportCard,
        SecurityEvent,
    )
    from workflow.models import AuditEvent, WorkItem

    student = hold.student
    parents = [
        link.parent
        for link in ParentLink.objects.filter(school=hold.school, student=student).select_related(
            "parent"
        )
    ]
    needles = _needles_for_child(student=student, parents=parents)
    replacement = f"[removed:{student.pk}]"
    old_name = student.full_name

    student.full_name = f"Removed student {student.pk}"
    student.guardian_name = ""
    student.guardian_phone = ""
    student.admission_number = f"REMOVED-{student.pk}"
    student.personal_data_purged_at = timezone.now()
    student.save(
        update_fields=[
            "full_name",
            "guardian_name",
            "guardian_phone",
            "admission_number",
            "personal_data_purged_at",
        ]
    )

    # Leave free-text (rows kept as aggregates via student FK).
    for leave in LeaveRequest.objects.filter(school=hold.school, student=student):
        leave.reason = _redact_text(leave.reason, needles, replacement) or f"Removed reason {student.pk}"
        leave.decision_reason = _redact_text(leave.decision_reason, needles, replacement)
        leave.save(update_fields=["reason", "decision_reason", "updated_at"])

    # Notifications + delivery errors.
    name_q = Q(title__icontains=old_name) | Q(body__icontains=old_name) if old_name else Q(pk__in=[])
    for note in Notification.objects.filter(school=hold.school).filter(
        Q(source_type="student", source_id=student.pk) | name_q
    ):
        note.title = _redact_text(note.title, needles, replacement) or f"Notice about student {student.pk}"
        note.body = (
            _redact_text(note.body, needles, replacement)
            or "Personal details removed after a deletion request."
        )
        # If title/body still somehow match, hard-replace.
        if _text_has_needle(note.title, needles) or _text_has_needle(note.body, needles):
            note.title = f"Notice about student {student.pk}"
            note.body = "Personal details removed after a deletion request."
        note.save(update_fields=["title", "body"])
        for delivery in NotificationDelivery.objects.filter(school=hold.school, notification=note):
            if _text_has_needle(delivery.last_error, needles):
                delivery.last_error = "redacted"
                delivery.save(update_fields=["last_error"])

    # Broad notification/delivery scrub for parent contact leakage in any row.
    for note in Notification.objects.filter(school=hold.school):
        if not (_text_has_needle(note.title, needles) or _text_has_needle(note.body, needles)):
            continue
        note.title = _redact_text(note.title, needles, replacement)
        note.body = _redact_text(note.body, needles, replacement)
        note.save(update_fields=["title", "body"])
    for delivery in NotificationDelivery.objects.filter(school=hold.school):
        if _text_has_needle(delivery.last_error, needles):
            delivery.last_error = _redact_text(delivery.last_error, needles, "redacted")
            delivery.save(update_fields=["last_error"])

    # Announcements / attachment metadata that named the child.
    for ann in Announcement.objects.filter(school=hold.school):
        changed = []
        for field in ("title", "body", "attachment_name", "attachment_path"):
            raw = getattr(ann, field) or ""
            if _text_has_needle(raw, needles):
                setattr(ann, field, _redact_text(raw, needles, replacement))
                changed.append(field)
        if changed:
            ann.save(update_fields=[*changed, "updated_at"])

    # Report-card snapshots.
    for card in ReportCard.objects.filter(school=hold.school, student=student):
        if card.snapshot and _text_has_needle(card.snapshot, needles):
            card.snapshot = _redact_json(card.snapshot, needles, replacement)
            card.save(update_fields=["snapshot"])

    # Workflow free text.
    for item in WorkItem.objects.filter(school=hold.school):
        changed = []
        for field in ("title", "reason", "cover_reason"):
            raw = getattr(item, field) or ""
            if _text_has_needle(raw, needles):
                setattr(item, field, _redact_text(raw, needles, replacement))
                changed.append(field)
        if changed:
            item.save(update_fields=changed)

    # Append-only / immutable audit trails: force-redact personal strings only.
    for event in AuditEvent.unscoped.filter(school=hold.school):
        updates = {}
        if _text_has_needle(event.note, needles):
            updates["note"] = _redact_text(event.note, needles, replacement)
        if _text_has_needle(event.old_value, needles):
            updates["old_value"] = _redact_json(event.old_value, needles, replacement)
        if _text_has_needle(event.new_value, needles):
            updates["new_value"] = _redact_json(event.new_value, needles, replacement)
        if updates:
            _force_update(AuditEvent.unscoped.filter(pk=event.pk), **updates)

    for event in SchoolAuditEvent.unscoped.filter(school=hold.school):
        updates = {}
        if _text_has_needle(event.note, needles):
            updates["note"] = _redact_text(event.note, needles, replacement)
        if _text_has_needle(event.old_value, needles):
            updates["old_value"] = _redact_json(event.old_value, needles, replacement)
        if _text_has_needle(event.new_value, needles):
            updates["new_value"] = _redact_json(event.new_value, needles, replacement)
        if updates:
            _force_update(SchoolAuditEvent.unscoped.filter(pk=event.pk), **updates)

    for event in SecurityEvent.unscoped.filter(school=hold.school):
        updates = {}
        if _text_has_needle(event.note, needles):
            updates["note"] = _redact_text(event.note, needles, replacement)
        if updates:
            _force_update(SecurityEvent.unscoped.filter(pk=event.pk), **updates)

    # Marks, attendance, and leave rows stay (anonymised via student FK); no delete.
    hold.status = ChildDeletionHold.Status.PURGED
    hold.purged_at = timezone.now()
    hold.save(update_fields=["status", "purged_at"])
    record_school_audit(
        hold.school,
        actor,
        SchoolAuditEvent.Action.CHILD_DELETE_PURGE,
        note=f"Purged personal fields for student {student.pk}",
        new_value={"student_id": student.pk, "hold_id": hold.pk},
    )
    return hold


@transaction.atomic
def start_school_deletion_hold(*, actor, school, request_reference: str, checklist: dict | None = None):
    from datetime import timedelta

    from school.tenancy import tenant_context

    _require_platform(actor)
    ref = " ".join((request_reference or "").split())
    if len(ref) < 4:
        raise DataRightsError("Enter the written request reference.")
    days = int(getattr(settings, "DATA_DELETION_HOLD_DAYS", 30))
    with tenant_context(school):
        hold = SchoolDeletionHold.objects.create(
            school=school,
            requested_by=actor,
            request_reference=ref[:200],
            hold_until=timezone.now() + timedelta(days=days),
            checklist=checklist or {"backups_noted": False, "admin_confirmed": False},
        )
        record_school_audit(
            school,
            actor,
            SchoolAuditEvent.Action.SCHOOL_DELETE_HOLD,
            note=f"School deletion hold (ref {ref})",
            new_value={"hold_id": hold.pk},
        )
    return hold


@transaction.atomic
def signoff_school_deletion(*, actor, hold: SchoolDeletionHold, checklist: dict):
    _require_platform(actor)
    hold.checklist = checklist or {}
    hold.signed_off_by = actor
    hold.signed_off_at = timezone.now()
    hold.save(update_fields=["checklist", "signed_off_by", "signed_off_at"])
    return hold


@transaction.atomic
def purge_school_personal_data(*, actor, hold: SchoolDeletionHold):
    _require_platform(actor)
    if hold.status != SchoolDeletionHold.Status.HOLD:
        raise DataRightsError("That hold is not open.")
    if hold.signed_off_at is None:
        raise DataRightsError("Sign off the checklist before purge.")
    if timezone.now() < hold.hold_until:
        raise DataRightsError("The hold period is still active.")
    school = hold.school
    # Anonymise people; keep aggregate-friendly ids.
    for student in Student.unscoped.filter(school=school):
        student.full_name = f"Removed student {student.pk}"
        student.guardian_name = ""
        student.guardian_phone = ""
        student.admission_number = f"REMOVED-{student.pk}"
        student.personal_data_purged_at = timezone.now()
        student.save(
            update_fields=[
                "full_name",
                "guardian_name",
                "guardian_phone",
                "admission_number",
                "personal_data_purged_at",
            ]
        )
    for user in User.objects.filter(school=school):
        user.full_name = f"Removed user {user.pk}"
        user.email = ""
        user.is_active = False
        user.save(update_fields=["full_name", "email", "is_active"])
    hold.status = SchoolDeletionHold.Status.PURGED
    hold.purged_at = timezone.now()
    hold.save(update_fields=["status", "purged_at"])
    record_school_audit(
        school,
        actor,
        SchoolAuditEvent.Action.SCHOOL_DELETE_PURGE,
        note="School personal data purged after hold + sign-off",
        new_value={"hold_id": hold.pk},
    )
    return hold
