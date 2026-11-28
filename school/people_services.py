"""School-admin people: single create, bulk CSV, move, audit. Passwords never logged."""

from __future__ import annotations

import csv
import io
import re
import secrets
from dataclasses import dataclass, field
from datetime import timedelta

from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from .accounts import apply_temporary_password, generate_username
from .forms import clean_phone
from .models import (
    BulkImportBatch,
    CredentialsSheet,
    ParentLink,
    School,
    SchoolAuditEvent,
    Section,
    Student,
    StudentSectionHistory,
    Subject,
    Teacher,
    TeacherSubject,
    User,
)
from .signals import write_security_event

# Defaults (also listed in the Phase 7a report).
ADMIN_CREATABLE_ROLES = (
    User.Role.TEACHER,
    User.Role.PARENT,
    User.Role.COORDINATOR,
)
MAX_CSV_ROWS = 200
MAX_CSV_BYTES = 256 * 1024
UPLOAD_RATE_LIMIT = 20  # per school admin per hour
PREVIEW_TTL = timedelta(hours=1)
CREDENTIALS_TTL = timedelta(hours=1)
_USERNAME_VALIDATOR = UnicodeUsernameValidator()
_ROLE_LETTER = {
    User.Role.ADMIN: "A",
    User.Role.COORDINATOR: "C",
    User.Role.MANAGEMENT: "M",
    User.Role.TEACHER: "T",
    User.Role.PARENT: "P",
}

CSV_HEADERS = {
    BulkImportBatch.Kind.TEACHERS: [
        "full_name",
        "username",
        "employee_code",
        "email",
        "phone",
        "subject_codes",
        "section_labels",
    ],
    BulkImportBatch.Kind.PARENTS: [
        "full_name",
        "username",
        "email",
        "phone",
        "admission_numbers",
    ],
    BulkImportBatch.Kind.STUDENTS: [
        "full_name",
        "admission_number",
        "roll_number",
        "grade",
        "section",
        "guardian_name",
        "guardian_phone",
    ],
    BulkImportBatch.Kind.LINKS: ["parent_username", "admission_number"],
}


class PeopleError(ValidationError):
    """Plain-language refusal for the school office UI."""


def require_writable_school(school):
    state = school.access_state()
    if state == School.Access.BLOCKED:
        raise PeopleError("This school’s subscription has ended. You cannot add or change people.")
    if state == School.Access.READ_ONLY:
        raise PeopleError("This school is in its grace period (read-only). You cannot add or change people.")


def require_school_admin(actor, school):
    if not actor.is_authenticated or actor.role != User.Role.ADMIN:
        raise PermissionDenied
    if actor.school_id != school.pk:
        raise PermissionDenied
    require_writable_school(school)


def _audit(school, actor, action, note="", old=None, new=None):
    """SchoolAuditEvent without passwords. SecurityEvent covers login-side actions too."""
    if new and isinstance(new, dict):
        new = {k: v for k, v in new.items() if k != "password"}
    if old and isinstance(old, dict):
        old = {k: v for k, v in old.items() if k != "password"}
    return SchoolAuditEvent.objects.create(
        school=school,
        actor=actor,
        action=action,
        note=(note or "")[:500],
        old_value=old,
        new_value=new,
    )


def neutralize_csv_cell(value):
    """Prefix formula-like cells so spreadsheet apps do not execute them."""
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def suggest_username(school, role, full_name):
    """Suggest a unique username from the person’s name (editable by the admin)."""
    if role not in _ROLE_LETTER:
        raise PeopleError("That role cannot be created here.")
    letter = _ROLE_LETTER[role]
    parts = [p for p in re.split(r"\s+", (full_name or "").strip()) if p]
    stem = re.sub(r"[^a-z0-9]", "", (parts[-1] if parts else "user").lower())[:8] or "user"
    for attempt in range(50):
        if attempt == 0:
            candidate = f"{letter}{stem}"
        else:
            candidate = f"{letter}{stem}{attempt}"
        candidate = candidate[:30]
        try:
            _USERNAME_VALIDATOR(candidate)
        except ValidationError:
            continue
        if not User.objects.filter(school=school, username__iexact=candidate).exists():
            return candidate
    return generate_username(school, role)


def _clean_username(school, role, username, *, exclude_pk=None):
    username = (username or "").strip()
    if not username:
        raise PeopleError("Enter a username.")
    try:
        _USERNAME_VALIDATOR(username)
    except ValidationError as exc:
        raise PeopleError(exc.messages[0] if exc.messages else "That username is not valid.") from exc
    taken = User.objects.filter(school=school, username__iexact=username)
    if exclude_pk:
        taken = taken.exclude(pk=exclude_pk)
    if taken.exists():
        raise PeopleError("That username is already used at this school.")
    return username


def _optional_email(value):
    return (value or "").strip().lower()


def _optional_phone(value):
    try:
        return clean_phone(value or "", required=False)
    except ValidationError as exc:
        raise PeopleError(exc.messages[0] if exc.messages else "Enter a valid phone number.") from exc


def _section_from_label(school, grade, name):
    grade = (grade or "").strip()
    name = (name or "").strip()
    if not grade or not name:
        raise PeopleError("Enter the class grade and section name.")
    section = Section.objects.filter(
        school=school, grade__iexact=grade, name__iexact=name, archived_at__isnull=True
    ).first()
    if section is None:
        raise PeopleError(f"No class {grade} {name} was found.")
    return section


def _parse_section_labels(school, raw):
    """'6-A;7-B' or '6 A, 7 B' → Section list."""
    sections = []
    text = (raw or "").strip()
    if not text:
        return sections
    for chunk in re.split(r"[;,]", text):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = re.split(r"[\s\-]+", chunk, maxsplit=1)
        if len(parts) != 2:
            raise PeopleError(f"Could not read section “{chunk}”. Use grade and name, like 6-A.")
        sections.append(_section_from_label(school, parts[0], parts[1]))
    return sections


def _parse_subject_codes(school, raw):
    subjects = []
    text = (raw or "").strip()
    if not text:
        return subjects
    for code in re.split(r"[;,]", text):
        code = code.strip()
        if not code:
            continue
        subject = Subject.objects.filter(school=school, code__iexact=code).first()
        if subject is None:
            raise PeopleError(f"No subject with code {code} was found.")
        subjects.append(subject)
    return subjects


def _students_from_admissions(school, raw):
    students = []
    text = (raw or "").strip()
    if not text:
        return students
    for adm in re.split(r"[;,]", text):
        adm = adm.strip()
        if not adm:
            continue
        student = Student.objects.filter(
            school=school, admission_number__iexact=adm, archived_at__isnull=True
        ).first()
        if student is None:
            raise PeopleError(f"No student with admission number {adm} was found.")
        students.append(student)
    return students


@transaction.atomic
def create_login_user(
    *,
    actor,
    school,
    role,
    full_name,
    username=None,
    email="",
    phone="",
    employee_code="",
    sections=None,
    subjects=None,
    students=None,
):
    """Create a teacher, parent, or coordinator with a one-time temporary password."""
    require_school_admin(actor, school)
    if role not in ADMIN_CREATABLE_ROLES:
        raise PeopleError("School admins can create teachers, parents, and coordinators only.")
    full_name = " ".join((full_name or "").split())
    if len(full_name) < 2:
        raise PeopleError("Enter the person’s full name.")
    email = _optional_email(email)
    phone = _optional_phone(phone)
    username = _clean_username(school, role, username or suggest_username(school, role, full_name))

    user = User(
        school=school,
        username=username,
        full_name=full_name,
        email=email,
        phone=phone if role != User.Role.TEACHER else "",
        role=role,
    )
    password = apply_temporary_password(user)
    user.save()

    teacher = None
    if role == User.Role.TEACHER:
        code = (employee_code or "").strip() or username
        if Teacher.objects.filter(school=school, employee_code__iexact=code).exists():
            raise PeopleError("This employee code is already used.")
        teacher = Teacher.objects.create(
            school=school, user=user, employee_code=code, phone=phone
        )
        for section in sections or []:
            if section.school_id != school.pk:
                raise PermissionDenied
            section.class_teacher = teacher
            section.save(update_fields=["class_teacher"])
        for subject in subjects or []:
            if subject.school_id != school.pk:
                raise PermissionDenied
            TeacherSubject.objects.get_or_create(school=school, teacher=teacher, subject=subject)

    if role == User.Role.PARENT:
        for student in students or []:
            if student.school_id != school.pk:
                raise PermissionDenied
            ParentLink.objects.get_or_create(school=school, parent=user, student=student)

    from .models import SecurityEvent

    write_security_event(
        school=school,
        action=SecurityEvent.Action.USER_CREATED,
        username=username,
        actor=actor,
        note=role,
    )
    _audit(
        school,
        actor,
        SchoolAuditEvent.Action.USER_CREATE,
        note=f"Created {role} {username}",
        new={"username": username, "role": role, "full_name": full_name},
    )
    return {"user": user, "teacher": teacher, "username": username, "password": password}


@transaction.atomic
def create_student_record(
    *,
    actor,
    school,
    full_name,
    admission_number,
    roll_number,
    section,
    guardian_name="",
    guardian_phone="",
):
    require_school_admin(actor, school)
    full_name = " ".join((full_name or "").split())
    if len(full_name) < 2:
        raise PeopleError("Enter the student’s full name.")
    admission_number = (admission_number or "").strip()
    roll_number = (roll_number or "").strip()
    if not admission_number:
        raise PeopleError("Enter the admission number.")
    if not roll_number:
        raise PeopleError("Enter the roll number.")
    if section.school_id != school.pk or section.archived_at:
        raise PeopleError("Choose a section at this school.")
    if Student.objects.filter(school=school, admission_number__iexact=admission_number).exists():
        raise PeopleError("That admission number is already on the roll.")
    if Student.objects.filter(section=section, roll_number=roll_number, archived_at__isnull=True).exists():
        raise PeopleError(f"Roll number {roll_number} is already used in {section.label}.")
    phone = _optional_phone(guardian_phone)
    student = Student.objects.create(
        school=school,
        section=section,
        full_name=full_name,
        admission_number=admission_number,
        roll_number=roll_number,
        guardian_name=" ".join((guardian_name or "").split()),
        guardian_phone=phone,
    )
    _audit(
        school,
        actor,
        SchoolAuditEvent.Action.USER_CREATE,
        note=f"Added student {admission_number}",
        new={
            "admission_number": admission_number,
            "full_name": full_name,
            "section_id": section.pk,
        },
    )
    return student


@transaction.atomic
def move_student(*, actor, school, student, to_section, note="", roll_number=None):
    require_school_admin(actor, school)
    if student.school_id != school.pk:
        raise PermissionDenied
    if to_section.school_id != school.pk or to_section.archived_at:
        raise PeopleError("Choose a section at this school.")
    if student.section_id == to_section.pk:
        raise PeopleError("That student is already in this section.")
    new_roll = (roll_number or student.roll_number or "").strip()
    if not new_roll:
        raise PeopleError("Enter a roll number for the new section.")
    if (
        Student.objects.filter(section=to_section, roll_number=new_roll, archived_at__isnull=True)
        .exclude(pk=student.pk)
        .exists()
    ):
        raise PeopleError(f"Roll number {new_roll} is already used in {to_section.label}.")
    from_section = student.section
    old_roll = student.roll_number
    StudentSectionHistory.objects.create(
        school=school,
        student=student,
        from_section=from_section,
        to_section=to_section,
        moved_by=actor,
        note=(note or "")[:200],
    )
    student.section = to_section
    student.roll_number = new_roll
    student.save(update_fields=["section", "roll_number"])
    _audit(
        school,
        actor,
        SchoolAuditEvent.Action.STUDENT_MOVE,
        note=f"Moved {student.admission_number}",
        old={"section_id": from_section.pk, "roll_number": old_roll},
        new={"section_id": to_section.pk, "roll_number": new_roll},
    )
    return student


@transaction.atomic
def reset_school_user_password(*, actor, school, user):
    from karobapaar.platform.services import reset_password

    from .notify import notify_password_reset_admin

    require_school_admin(actor, school)
    if user.school_id != school.pk:
        raise PermissionDenied
    password = reset_password(actor=actor, user=user, source="school", school_admin=True)
    _audit(
        school,
        actor,
        SchoolAuditEvent.Action.USER_RESET,
        note=f"Reset password for {user.username}",
        new={"username": user.username},
    )
    try:
        notify_password_reset_admin(school=school, admin_user=actor, target_user=user)
    except Exception:  # noqa: BLE001 — password reset must succeed even if notify fails
        import logging

        logging.getLogger("karobapaar.notify").exception(
            "notify_password_reset_admin_failed admin_id=%s target_id=%s",
            actor.pk,
            user.pk,
        )
    return password


@transaction.atomic
def set_school_user_active(*, actor, school, user, active):
    from karobapaar.platform.services import set_user_active

    require_school_admin(actor, school)
    if user.school_id != school.pk:
        raise PermissionDenied
    set_user_active(
        actor=actor, user=user, active=active, source="school", school_admin=True
    )
    action = (
        SchoolAuditEvent.Action.USER_REACTIVATE
        if active
        else SchoolAuditEvent.Action.USER_DEACTIVATE
    )
    _audit(
        school,
        actor,
        action,
        note=f"{'Reactivated' if active else 'Deactivated'} {user.username}",
        new={"username": user.username, "is_active": bool(active)},
    )
    return user


def csv_template(kind):
    headers = CSV_HEADERS[kind]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    return buf.getvalue()


def _check_upload_rate(school, actor):
    key = f"bulk-upload:{school.pk}:{actor.pk}"
    count = cache.get(key, 0)
    if count >= UPLOAD_RATE_LIMIT:
        raise PeopleError("Too many uploads in the last hour. Wait and try again.")
    cache.set(key, count + 1, timeout=3600)


@dataclass
class PreviewRow:
    line: int
    data: dict
    errors: list = field(default_factory=list)
    action: str = "create"  # create | skip | update

    @property
    def ok(self):
        return not self.errors


def _read_csv_rows(content: bytes, kind: str):
    if len(content) > MAX_CSV_BYTES:
        raise PeopleError(f"That file is too large. Keep it under {MAX_CSV_BYTES // 1024} KB.")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise PeopleError("Upload a UTF-8 CSV file.") from exc
    reader = csv.DictReader(io.StringIO(text))
    expected = CSV_HEADERS[kind]
    if reader.fieldnames is None:
        raise PeopleError("That CSV has no header row.")
    headers = [h.strip() for h in reader.fieldnames]
    missing = [h for h in expected if h not in headers]
    if missing:
        raise PeopleError(f"Missing columns: {', '.join(missing)}.")
    rows = []
    for index, raw in enumerate(reader, start=2):
        if index - 1 > MAX_CSV_ROWS:
            raise PeopleError(f"This file has more than {MAX_CSV_ROWS} data rows.")
        data = {key: (raw.get(key) or "").strip() for key in expected}
        rows.append((index, data))
    if not rows:
        raise PeopleError("That CSV has no data rows.")
    if len(rows) > MAX_CSV_ROWS:
        raise PeopleError(f"This file has more than {MAX_CSV_ROWS} data rows.")
    return rows


def _preview_teacher(school, line, data, mode):
    row = PreviewRow(line=line, data=data)
    try:
        full_name = " ".join(data["full_name"].split())
        if len(full_name) < 2:
            row.errors.append("Enter the teacher’s full name.")
        username = data["username"] or suggest_username(school, User.Role.TEACHER, full_name or "teacher")
        existing = User.objects.filter(school=school, username__iexact=username).first()
        if existing:
            if mode == BulkImportBatch.Mode.SKIP:
                row.action = "skip"
            elif existing.role != User.Role.TEACHER:
                row.errors.append(f"{username} exists but is not a teacher.")
            else:
                row.action = "update"
                _clean_username(school, User.Role.TEACHER, username, exclude_pk=existing.pk)
        else:
            _clean_username(school, User.Role.TEACHER, username)
        if data["email"]:
            _optional_email(data["email"])
        if data["phone"]:
            _optional_phone(data["phone"])
        code = data["employee_code"] or username
        taken = Teacher.objects.filter(school=school, employee_code__iexact=code)
        if existing and hasattr(existing, "teacher_profile"):
            taken = taken.exclude(pk=existing.teacher_profile.pk)
        if taken.exists() and row.action != "skip":
            row.errors.append("This employee code is already used.")
        _parse_subject_codes(school, data["subject_codes"])
        _parse_section_labels(school, data["section_labels"])
        row.data = {**data, "username": username, "full_name": full_name, "employee_code": code}
    except PeopleError as exc:
        row.errors.extend(exc.messages if hasattr(exc, "messages") else [str(exc)])
    return row


def _preview_parent(school, line, data, mode):
    row = PreviewRow(line=line, data=data)
    try:
        full_name = " ".join(data["full_name"].split())
        if len(full_name) < 2:
            row.errors.append("Enter the parent’s full name.")
        username = data["username"] or suggest_username(school, User.Role.PARENT, full_name or "parent")
        existing = User.objects.filter(school=school, username__iexact=username).first()
        if existing:
            if mode == BulkImportBatch.Mode.SKIP:
                row.action = "skip"
            elif existing.role != User.Role.PARENT:
                row.errors.append(f"{username} exists but is not a parent.")
            else:
                row.action = "update"
                _clean_username(school, User.Role.PARENT, username, exclude_pk=existing.pk)
        else:
            _clean_username(school, User.Role.PARENT, username)
        if data["email"]:
            _optional_email(data["email"])
        if data["phone"]:
            _optional_phone(data["phone"])
        _students_from_admissions(school, data["admission_numbers"])
        row.data = {**data, "username": username, "full_name": full_name}
    except PeopleError as exc:
        row.errors.extend(exc.messages if hasattr(exc, "messages") else [str(exc)])
    return row


def _preview_student(school, line, data, mode):
    row = PreviewRow(line=line, data=data)
    try:
        full_name = " ".join(data["full_name"].split())
        if len(full_name) < 2:
            row.errors.append("Enter the student’s full name.")
        admission = data["admission_number"].strip()
        if not admission:
            row.errors.append("Enter the admission number.")
        if not data["roll_number"].strip():
            row.errors.append("Enter the roll number.")
        section = _section_from_label(school, data["grade"], data["section"])
        existing = Student.objects.filter(school=school, admission_number__iexact=admission).first()
        if existing:
            if mode == BulkImportBatch.Mode.SKIP:
                row.action = "skip"
            else:
                row.action = "update"
        else:
            clash = Student.objects.filter(
                section=section, roll_number=data["roll_number"].strip(), archived_at__isnull=True
            ).exists()
            if clash:
                row.errors.append(f"Roll number {data['roll_number']} is already used in {section.label}.")
        if data["guardian_phone"]:
            _optional_phone(data["guardian_phone"])
        row.data = {**data, "full_name": full_name, "section_id": section.pk}
    except PeopleError as exc:
        row.errors.extend(exc.messages if hasattr(exc, "messages") else [str(exc)])
    return row


def _preview_link(school, line, data, mode):
    row = PreviewRow(line=line, data=data)
    try:
        parent = User.objects.filter(
            school=school, username__iexact=data["parent_username"], role=User.Role.PARENT
        ).first()
        if parent is None:
            row.errors.append(f"No parent login named {data['parent_username']} was found.")
        student = Student.objects.filter(
            school=school,
            admission_number__iexact=data["admission_number"],
            archived_at__isnull=True,
        ).first()
        if student is None:
            row.errors.append(f"No student with admission number {data['admission_number']} was found.")
        if parent and student:
            exists = ParentLink.objects.filter(school=school, parent=parent, student=student).exists()
            if exists:
                row.action = "skip" if mode == BulkImportBatch.Mode.SKIP else "update"
            row.data = {
                **data,
                "parent_id": parent.pk,
                "student_id": student.pk,
            }
    except PeopleError as exc:
        row.errors.extend(exc.messages if hasattr(exc, "messages") else [str(exc)])
    return row


_PREVIEWERS = {
    BulkImportBatch.Kind.TEACHERS: _preview_teacher,
    BulkImportBatch.Kind.PARENTS: _preview_parent,
    BulkImportBatch.Kind.STUDENTS: _preview_student,
    BulkImportBatch.Kind.LINKS: _preview_link,
}


@transaction.atomic
def dry_run_bulk_import(*, actor, school, kind, content, mode=BulkImportBatch.Mode.SKIP):
    require_school_admin(actor, school)
    _check_upload_rate(school, actor)
    if kind not in CSV_HEADERS:
        raise PeopleError("Choose a valid import type.")
    if mode not in BulkImportBatch.Mode.values:
        raise PeopleError("Choose whether to skip or update existing rows.")
    raw_rows = _read_csv_rows(content, kind)
    previewer = _PREVIEWERS[kind]
    preview = []
    error_count = 0
    for line, data in raw_rows:
        row = previewer(school, line, data, mode)
        if not row.ok:
            error_count += 1
        preview.append(
            {
                "line": row.line,
                "data": row.data,
                "errors": row.errors,
                "action": row.action,
                "ok": row.ok,
            }
        )
    batch = BulkImportBatch.objects.create(
        school=school,
        kind=kind,
        status=BulkImportBatch.Status.PREVIEW,
        mode=mode,
        row_count=len(preview),
        error_count=error_count,
        preview=preview,
        created_by=actor,
        expires_at=timezone.now() + PREVIEW_TTL,
    )
    return batch


def _apply_teacher_row(school, actor, data, action):
    credentials = None
    if action == "skip":
        return None
    subjects = _parse_subject_codes(school, data.get("subject_codes", ""))
    sections = _parse_section_labels(school, data.get("section_labels", ""))
    if action == "update":
        user = User.objects.get(school=school, username__iexact=data["username"])
        user.full_name = data["full_name"]
        user.email = _optional_email(data.get("email"))
        user.save(update_fields=["full_name", "email"])
        teacher = user.teacher_profile
        teacher.employee_code = data["employee_code"]
        teacher.phone = _optional_phone(data.get("phone"))
        teacher.save()
        for subject in subjects:
            TeacherSubject.objects.get_or_create(school=school, teacher=teacher, subject=subject)
        for section in sections:
            section.class_teacher = teacher
            section.save(update_fields=["class_teacher"])
        _audit(
            school,
            actor,
            SchoolAuditEvent.Action.USER_UPDATE,
            note=f"Updated teacher {user.username}",
            new={"username": user.username},
        )
        return None
    result = create_login_user(
        actor=actor,
        school=school,
        role=User.Role.TEACHER,
        full_name=data["full_name"],
        username=data["username"],
        email=data.get("email", ""),
        phone=data.get("phone", ""),
        employee_code=data["employee_code"],
        sections=sections,
        subjects=subjects,
    )
    return {
        "username": result["username"],
        "full_name": data["full_name"],
        "role": User.Role.TEACHER,
        "password": result["password"],
    }


def _apply_parent_row(school, actor, data, action):
    if action == "skip":
        return None
    students = _students_from_admissions(school, data.get("admission_numbers", ""))
    if action == "update":
        user = User.objects.get(school=school, username__iexact=data["username"])
        user.full_name = data["full_name"]
        user.email = _optional_email(data.get("email"))
        user.phone = _optional_phone(data.get("phone"))
        user.save(update_fields=["full_name", "email", "phone"])
        for student in students:
            ParentLink.objects.get_or_create(school=school, parent=user, student=student)
        _audit(
            school,
            actor,
            SchoolAuditEvent.Action.USER_UPDATE,
            note=f"Updated parent {user.username}",
            new={"username": user.username},
        )
        return None
    result = create_login_user(
        actor=actor,
        school=school,
        role=User.Role.PARENT,
        full_name=data["full_name"],
        username=data["username"],
        email=data.get("email", ""),
        phone=data.get("phone", ""),
        students=students,
    )
    return {
        "username": result["username"],
        "full_name": data["full_name"],
        "role": User.Role.PARENT,
        "password": result["password"],
    }


def _apply_student_row(school, actor, data, action):
    if action == "skip":
        return None
    section = Section.objects.get(pk=data["section_id"], school=school)
    if action == "update":
        student = Student.objects.get(school=school, admission_number__iexact=data["admission_number"])
        old_section_id = student.section_id
        student.full_name = data["full_name"]
        student.guardian_name = data.get("guardian_name", "")
        student.guardian_phone = _optional_phone(data.get("guardian_phone", ""))
        if student.section_id != section.pk:
            move_student(
                actor=actor,
                school=school,
                student=student,
                to_section=section,
                roll_number=data["roll_number"],
                note="Bulk import update",
            )
        else:
            student.roll_number = data["roll_number"]
            student.save()
        _audit(
            school,
            actor,
            SchoolAuditEvent.Action.USER_UPDATE,
            note=f"Updated student {student.admission_number}",
            old={"section_id": old_section_id},
            new={"section_id": section.pk},
        )
        return None
    create_student_record(
        actor=actor,
        school=school,
        full_name=data["full_name"],
        admission_number=data["admission_number"],
        roll_number=data["roll_number"],
        section=section,
        guardian_name=data.get("guardian_name", ""),
        guardian_phone=data.get("guardian_phone", ""),
    )
    return None


def _apply_link_row(school, actor, data, action):
    if action == "skip":
        return None
    parent = User.objects.get(pk=data["parent_id"], school=school)
    student = Student.objects.get(pk=data["student_id"], school=school)
    ParentLink.objects.get_or_create(school=school, parent=parent, student=student)
    _audit(
        school,
        actor,
        SchoolAuditEvent.Action.USER_UPDATE,
        note=f"Linked {parent.username} to {student.admission_number}",
        new={"parent": parent.username, "admission_number": student.admission_number},
    )
    return None


_APPLIERS = {
    BulkImportBatch.Kind.TEACHERS: _apply_teacher_row,
    BulkImportBatch.Kind.PARENTS: _apply_parent_row,
    BulkImportBatch.Kind.STUDENTS: _apply_student_row,
    BulkImportBatch.Kind.LINKS: _apply_link_row,
}


@transaction.atomic
def commit_bulk_import(*, actor, school, batch):
    require_school_admin(actor, school)
    if batch.school_id != school.pk or batch.created_by_id != actor.pk:
        raise PermissionDenied
    if batch.status != BulkImportBatch.Status.PREVIEW:
        raise PeopleError("This import was already finished or cancelled.")
    if batch.expires_at < timezone.now():
        batch.status = BulkImportBatch.Status.EXPIRED
        batch.save(update_fields=["status"])
        raise PeopleError("This preview has expired. Upload the file again.")
    if batch.error_count:
        raise PeopleError("Fix the row errors before confirming. Nothing was created.")

    credentials = []
    apply = _APPLIERS[batch.kind]
    for row in batch.preview:
        if not row.get("ok"):
            raise PeopleError("Fix the row errors before confirming. Nothing was created.")
        cred = apply(school, actor, row["data"], row.get("action") or "create")
        if cred:
            credentials.append(cred)

    batch.status = BulkImportBatch.Status.COMMITTED
    batch.confirmed_at = timezone.now()
    batch.save(update_fields=["status", "confirmed_at"])
    _audit(
        school,
        actor,
        SchoolAuditEvent.Action.BULK_IMPORT,
        note=f"Committed {batch.kind} import ({batch.row_count} rows)",
        new={"batch_id": batch.pk, "kind": batch.kind, "created_logins": len(credentials)},
    )

    sheet = None
    if credentials:
        token = secrets.token_urlsafe(24)
        payload = signing.dumps({"rows": credentials}, salt="credentials-sheet")
        sheet = CredentialsSheet.objects.create(
            school=school,
            batch=batch,
            token=token,
            payload=payload,
            created_by=actor,
            expires_at=timezone.now() + CREDENTIALS_TTL,
        )
    return {"batch": batch, "sheet": sheet, "created_logins": len(credentials)}


@transaction.atomic
def download_credentials_sheet(*, actor, school, token):
    require_school_admin(actor, school)
    sheet = CredentialsSheet.objects.select_for_update().filter(school=school, token=token).first()
    if sheet is None:
        raise PeopleError("That credentials sheet was not found.")
    if sheet.created_by_id != actor.pk:
        raise PermissionDenied
    if sheet.downloaded_at is not None:
        raise PeopleError("This credentials sheet was already downloaded and cannot be opened again.")
    if sheet.expires_at < timezone.now():
        raise PeopleError("This credentials sheet has expired.")
    try:
        data = signing.loads(sheet.payload, salt="credentials-sheet", max_age=int(CREDENTIALS_TTL.total_seconds()) + 60)
    except signing.BadSignature as exc:
        raise PeopleError("This credentials sheet is no longer valid.") from exc
    sheet.downloaded_at = timezone.now()
    sheet.save(update_fields=["downloaded_at"])
    # Clear stored secrets after first download.
    sheet.payload = ""
    sheet.save(update_fields=["payload"])

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["full_name", "username", "role", "temporary_password"])
    for row in data.get("rows", []):
        writer.writerow(
            [
                neutralize_csv_cell(row.get("full_name", "")),
                neutralize_csv_cell(row.get("username", "")),
                neutralize_csv_cell(row.get("role", "")),
                neutralize_csv_cell(row.get("password", "")),
            ]
        )
    return buf.getvalue()
