"""Marks and report cards. State changes go through workflow.services.

Extension points (not built in this phase): rank lists, AI remarks,
notifications, per-school report-card HTML templates.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from workflow import rules
from workflow.models import AuditEvent, WorkItem
from workflow.services import (
    WorkflowError,
    create_item,
    publish,
    request_correction,
    submit,
)

from .models import (
    CoScholasticGrade,
    Exam,
    ExamSubject,
    GradeBand,
    GradeScale,
    MarkEntry,
    MarksSheet,
    ParentLink,
    ReleaseSchedule,
    ReportCard,
    Section,
    Student,
    Subject,
    Teacher,
    TeacherSubject,
    TimetableSlot,
    User,
)

ZERO = Decimal("0")
HUNDRED = Decimal("100")

DEFAULT_GRADE_BANDS = (
    ("A1", "91", "100", 1),
    ("A2", "81", "90", 2),
    ("B1", "71", "80", 3),
    ("B2", "61", "70", 4),
    ("C1", "51", "60", 5),
    ("C2", "41", "50", 6),
    ("D", "33", "40", 7),
    ("E", "0", "32", 8),
)

DEFAULT_PASS_MARK = Decimal("33")


def ensure_default_grade_scale(school):
    """Create the default CBSE-style bands when the school has none active."""
    existing = GradeScale.objects.filter(school=school, is_active=True).first()
    if existing is not None:
        return existing
    scale = GradeScale.objects.create(
        school=school,
        name="Default",
        pass_mark=DEFAULT_PASS_MARK,
        is_active=True,
    )
    GradeBand.objects.bulk_create(
        [
            GradeBand(
                school=school,
                scale=scale,
                code=code,
                label=code,
                min_percent=Decimal(lo),
                max_percent=Decimal(hi),
                sort_order=order,
            )
            for code, lo, hi, order in DEFAULT_GRADE_BANDS
        ]
    )
    return scale


def active_grade_scale(school):
    scale = GradeScale.objects.filter(school=school, is_active=True).prefetch_related("bands").first()
    if scale is None:
        return ensure_default_grade_scale(school)
    return scale


def grade_for_percent(school, percent):
    """Return band code for a percentage, or '' if no band matches."""
    if percent is None:
        return ""
    scale = active_grade_scale(school)
    pct = Decimal(percent)
    for band in scale.bands.all():
        if band.min_percent <= pct <= band.max_percent:
            return band.code
    return ""


def _quantize(value):
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def teacher_profile(user):
    if not user.is_authenticated:
        return None
    return getattr(user, "teacher_profile", None)


def can_manage_marks_setup(user):
    return (
        user.is_authenticated
        and user.school_id is not None
        and user.role in (User.Role.ADMIN, User.Role.COORDINATOR)
    )


def can_release_report_cards(user):
    """Principal/admin (school admin) releases cards to parents."""
    return (
        user.is_authenticated
        and user.school_id is not None
        and user.role == User.Role.ADMIN
    )


def can_enter_co_scholastic(user, section):
    if not user.is_authenticated or user.school_id != section.school_id:
        return False
    if user.role == User.Role.ADMIN:
        return True
    profile = teacher_profile(user)
    if profile is None:
        return False
    return section.class_teacher_id == profile.pk


def sections_for_subject_teacher(user, subject):
    """Sections where this teacher may enter marks for the subject."""
    school = user.school
    profile = teacher_profile(user)
    if profile is None:
        return Section.objects.none()
    if not TeacherSubject.objects.filter(school=school, teacher=profile, subject=subject).exists():
        return Section.objects.none()
    section_ids = set(
        TimetableSlot.objects.filter(
            school=school,
            teacher=profile,
            subject=subject,
            work_item__kind=WorkItem.Kind.TIMETABLE,
            work_item__state=WorkItem.State.PUBLISHED,
            work_item__superseded_at__isnull=True,
        ).values_list("section_id", flat=True)
    )
    # Class teacher with a subject link may also enter for their own section.
    owned = Section.objects.filter(
        school=school, class_teacher=profile, archived_at__isnull=True
    ).values_list("pk", flat=True)
    section_ids.update(owned)
    return Section.objects.filter(school=school, pk__in=section_ids, archived_at__isnull=True)


def can_enter_marks(user, section, subject):
    if not user.is_authenticated or user.school_id != section.school_id:
        return False
    if user.role in (User.Role.ADMIN, User.Role.COORDINATOR):
        return True
    if user.role != User.Role.TEACHER:
        return False
    return sections_for_subject_teacher(user, subject).filter(pk=section.pk).exists()


def teacher_mark_assignments(user):
    """List of {section, subject} the teacher may enter."""
    profile = teacher_profile(user)
    if profile is None:
        return []
    links = list(
        TeacherSubject.objects.filter(school=user.school, teacher=profile).select_related("subject")
    )
    rows = []
    seen = set()
    for link in links:
        for section in sections_for_subject_teacher(user, link.subject):
            key = (section.pk, link.subject_id)
            if key in seen:
                continue
            seen.add(key)
            rows.append({"section": section, "subject": link.subject})
    return rows


def live_marks_sheet(exam, subject, section):
    return (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.MARKS,
            section=section,
            state=WorkItem.State.PUBLISHED,
            superseded_at__isnull=True,
            marks_sheet__exam=exam,
            marks_sheet__subject=subject,
        )
        .select_related("marks_sheet", "submitted_by", "created_by")
        .prefetch_related("mark_entries__student")
        .order_by("-revision", "-pk")
        .first()
    )


def approved_or_live_marks_sheet(exam, subject, section):
    """Latest non-superseded approved or published sheet (for report computation)."""
    return (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.MARKS,
            section=section,
            superseded_at__isnull=True,
            marks_sheet__exam=exam,
            marks_sheet__subject=subject,
            state__in=(WorkItem.State.APPROVED, WorkItem.State.PUBLISHED),
        )
        .select_related("marks_sheet")
        .prefetch_related("mark_entries")
        .order_by("-revision", "-pk")
        .first()
    )


def open_marks_sheet(exam, subject, section):
    return (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.MARKS,
            section=section,
            superseded_at__isnull=True,
            marks_sheet__exam=exam,
            marks_sheet__subject=subject,
        )
        .exclude(state=WorkItem.State.PUBLISHED)
        .select_related("marks_sheet", "submitted_by", "created_by", "supersedes")
        .prefetch_related("mark_entries__student")
        .order_by("-revision", "-pk")
        .first()
    )


def ensure_marks_draft(actor, exam, subject, section, *, reason="Update marks"):
    if getattr(section, "archived_at", None) is not None:
        raise WorkflowError("This section is archived.")
    if not ExamSubject.objects.filter(school=section.school, exam=exam, subject=subject).exists():
        raise WorkflowError("Add this subject to the exam with a max marks value first.")
    if not can_enter_marks(actor, section, subject):
        raise PermissionDenied
    existing = open_marks_sheet(exam, subject, section)
    if existing is not None:
        return existing
    live = live_marks_sheet(exam, subject, section)
    if live is not None:
        correction = request_correction(live, actor, reason)
        # request_correction copies mark entries and sheet when wired.
        if not MarksSheet.objects.filter(work_item=correction).exists():
            MarksSheet.objects.create(
                school=section.school,
                work_item=correction,
                exam=exam,
                subject=subject,
                section=section,
            )
        return correction
    title = f"{exam.name} · {section.label} · {subject.code}"
    item = create_item(
        actor=actor,
        owner=actor,
        school=section.school,
        kind=rules.MARKS,
        title=title,
        section=section,
        exam=exam,
        subject=subject,
    )
    return item


def max_marks_for(exam, subject):
    row = ExamSubject.objects.filter(exam=exam, subject=subject).first()
    if row is None:
        raise WorkflowError("This subject is not on the exam.")
    return row.max_marks


def save_mark_entries(item, actor, rows):
    """Save the grid. rows: list of {student, status, marks?}.

    A scored row with no marks yet is left out, so a teacher can save a
    half-finished sheet. Submitting still needs every student.
    """
    from school import access
    from workflow.services import _lock, _record, _require_full

    with transaction.atomic():
        item = _lock(item)
        _require_full(item.school)
        if item.kind != rules.MARKS:
            raise WorkflowError("Only a marks sheet holds exam marks.")
        if not access.can_edit_work_item(actor, item):
            raise PermissionDenied
        if item.state not in rules.OPEN_FOR_AUTHOR or item.superseded_at is not None:
            raise WorkflowError(
                f"You cannot edit these marks while they are {item.get_state_display().lower()}."
            )
        sheet = getattr(item, "marks_sheet", None)
        if sheet is None:
            raise WorkflowError("This marks item has no exam sheet.")
        if not can_enter_marks(actor, sheet.section, sheet.subject):
            raise PermissionDenied
        max_marks = max_marks_for(sheet.exam, sheet.subject)
        students = list(
            Student.objects.filter(
                school=item.school,
                section_id=sheet.section_id,
                archived_at__isnull=True,
            ).order_by("roll_number", "pk")
        )
        by_id = {s.pk: s for s in students}
        cleaned = []
        seen = set()
        for row in rows or []:
            student = row["student"]
            sid = student.pk if hasattr(student, "pk") else int(student)
            if sid not in by_id:
                raise WorkflowError("Choose a student from this class.")
            seen.add(sid)
            status = (row.get("status") or MarkEntry.Status.SCORED).strip()
            if status not in MarkEntry.Status.values:
                raise WorkflowError("Choose scored, absent, or exempt for every student.")
            marks = row.get("marks")
            if status == MarkEntry.Status.SCORED:
                if marks is None or marks == "":
                    continue
                try:
                    marks = _quantize(marks)
                except InvalidOperation:
                    marks = None
                if marks is None or not marks.is_finite():
                    raise WorkflowError(f"Enter a number for {by_id[sid].full_name}.")
                if marks < ZERO:
                    raise WorkflowError("Marks cannot be negative.")
                if marks > max_marks:
                    raise WorkflowError(
                        f"Marks cannot exceed {max_marks} for {sheet.subject.code}. Check {by_id[sid].full_name}."
                    )
            else:
                marks = None
            cleaned.append({"student": by_id[sid], "status": status, "marks": marks})
        if len(seen) != len(students):
            raise WorkflowError("Enter a row for every student in the section.")
        old_payload = _entry_payload(item)
        MarkEntry.objects.filter(work_item=item).delete()
        MarkEntry.objects.bulk_create(
            [
                MarkEntry(
                    school=item.school,
                    work_item=item,
                    student=row["student"],
                    status=row["status"],
                    marks=row["marks"],
                )
                for row in cleaned
            ]
        )
        before = item.state
        item.save(update_fields=["updated_at", "lock_version"])
        new_payload = [
            {
                "student_id": row["student"].pk,
                "name": row["student"].full_name,
                "status": row["status"],
                "marks": str(row["marks"]) if row["marks"] is not None else None,
            }
            for row in cleaned
        ]
        _record(
            item,
            actor,
            AuditEvent.Action.EDIT,
            before,
            {"marks": old_payload},
            {"marks": new_payload},
            "Marks updated.",
        )
        return item


def _entry_payload(item):
    rows = []
    for entry in item.mark_entries.select_related("student").order_by("student_id"):
        rows.append(
            {
                "student_id": entry.student_id,
                "name": entry.student.full_name,
                "status": entry.status,
                "marks": str(entry.marks) if entry.marks is not None else None,
            }
        )
    return rows


def copy_mark_entries(source, target):
    bulk = [
        MarkEntry(
            school=target.school,
            work_item=target,
            student_id=entry.student_id,
            status=entry.status,
            marks=entry.marks,
        )
        for entry in MarkEntry.objects.filter(work_item=source)
    ]
    if bulk:
        MarkEntry.objects.bulk_create(bulk)
    source_sheet = getattr(source, "marks_sheet", None)
    if source_sheet is not None and not MarksSheet.objects.filter(work_item=target).exists():
        MarksSheet.objects.create(
            school=target.school,
            work_item=target,
            exam_id=source_sheet.exam_id,
            subject_id=source_sheet.subject_id,
            section_id=source_sheet.section_id,
        )


def students_without_marks(item):
    """Active students in the sheet's section with no entry yet, in roll order."""
    return list(
        Student.objects.filter(
            school=item.school,
            section_id=item.marks_sheet.section_id,
            archived_at__isnull=True,
        )
        .exclude(pk__in=MarkEntry.objects.filter(work_item=item).values("student_id"))
        .order_by("roll_number", "pk")
    )


def assert_marks_ready_to_submit(item):
    sheet = getattr(item, "marks_sheet", None)
    if sheet is None:
        # Sandbox / bare workflow marks items have no sheet.
        return
    students = Student.objects.filter(
        school=item.school,
        section_id=sheet.section_id,
        archived_at__isnull=True,
    )
    count = students.count()
    entries = item.mark_entries.count()
    if count == 0:
        raise WorkflowError("This section has no students yet.")
    if entries != count:
        message = "Enter marks (or absent/exempt) for every student before submitting."
        missing = [s.full_name for s in students_without_marks(item)]
        if missing:
            more = f" and {len(missing) - 3} more" if len(missing) > 3 else ""
            message = f"{message} Still missing: {', '.join(missing[:3])}{more}."
        raise WorkflowError(message)
    max_marks = max_marks_for(sheet.exam, sheet.subject)
    for entry in item.mark_entries.all():
        if entry.status == MarkEntry.Status.SCORED:
            if entry.marks is None or entry.marks < ZERO or entry.marks > max_marks:
                raise WorkflowError("One or more mark values are outside the allowed range.")


def pending_marks_reviews(school):
    return (
        WorkItem.objects.filter(
            school=school,
            kind=WorkItem.Kind.MARKS,
            state=WorkItem.State.SUBMITTED,
            superseded_at__isnull=True,
        )
        .select_related("section", "submitted_by", "created_by", "marks_sheet__exam", "marks_sheet__subject")
        .order_by("submitted_at", "pk")
    )


def class_marks_summary(exam, section):
    """Per-subject status for coordinator: missing / draft / submitted / approved / live."""
    subjects = list(
        ExamSubject.objects.filter(school=section.school, exam=exam).select_related("subject")
    )
    rows = []
    for es in subjects:
        open_item = open_marks_sheet(exam, es.subject, section)
        live = live_marks_sheet(exam, es.subject, section)
        approved = approved_or_live_marks_sheet(exam, es.subject, section)
        status = "missing"
        item = open_item or approved or live
        if open_item is not None:
            status = open_item.state
        elif live is not None:
            status = "published"
        elif approved is not None:
            status = approved.state
        student_count = Student.objects.filter(
            school=section.school, section=section, archived_at__isnull=True
        ).count()
        entry_count = item.mark_entries.count() if item else 0
        rows.append(
            {
                "exam_subject": es,
                "subject": es.subject,
                "item": item,
                "status": status,
                "missing_entries": max(0, student_count - entry_count) if item else student_count,
            }
        )
    return rows


def entry_percentage(entry, max_marks):
    if entry is None or entry.status != MarkEntry.Status.SCORED or entry.marks is None:
        return None
    if max_marks <= ZERO:
        return None
    return _quantize(entry.marks / max_marks * HUNDRED)


def weighted_total_for_student(student, academic_year, term=None):
    """Weighted percentage across exams in the year (optional term filter).

    Exempt subjects are dropped from that exam's average. Absent counts as 0%
    (still in the denominator). Numeric zero is also 0% but status stays scored.
    """
    exams = Exam.objects.filter(
        school=student.school,
        academic_year=academic_year,
        archived_at__isnull=True,
    )
    if term:
        exams = exams.filter(term=term)
    exams = list(exams.order_by("term", "name", "pk"))
    weighted = ZERO
    weight_sum = ZERO
    lines = []
    for exam in exams:
        exam_subjects = list(
            ExamSubject.objects.filter(exam=exam).select_related("subject")
        )
        if not exam_subjects:
            continue
        exam_weight = Decimal(exam.weight)
        subject_scores = []
        for es in exam_subjects:
            item = approved_or_live_marks_sheet(exam, es.subject, student.section)
            entry = None
            if item is not None:
                entry = next(
                    (e for e in item.mark_entries.all() if e.student_id == student.pk),
                    None,
                )
            if entry is None:
                subject_scores.append(
                    {
                        "subject": es.subject.code,
                        "status": "missing",
                        "marks": None,
                        "max": str(es.max_marks),
                        "percent": str(ZERO),
                    }
                )
                continue
            if entry.status == MarkEntry.Status.EXEMPT:
                subject_scores.append(
                    {
                        "subject": es.subject.code,
                        "status": "exempt",
                        "marks": None,
                        "max": str(es.max_marks),
                        "percent": None,
                    }
                )
                continue
            if entry.status == MarkEntry.Status.ABSENT:
                pct = ZERO
                marks_val = None
            else:
                pct = entry_percentage(entry, es.max_marks) or ZERO
                marks_val = str(entry.marks)
            subject_scores.append(
                {
                    "subject": es.subject.code,
                    "status": entry.status,
                    "marks": marks_val,
                    "max": str(es.max_marks),
                    "percent": str(pct),
                }
            )
        included = [s for s in subject_scores if s["status"] != MarkEntry.Status.EXEMPT]
        if not included:
            lines.append(
                {
                    "exam": exam.name,
                    "term": exam.term,
                    "weight": str(exam_weight),
                    "percent": None,
                    "subjects": subject_scores,
                    "excluded": True,
                }
            )
            continue
        exam_pct = _quantize(
            sum(Decimal(s["percent"] or 0) for s in included) / Decimal(len(included))
        )
        weighted += exam_pct * exam_weight
        weight_sum += exam_weight
        lines.append(
            {
                "exam": exam.name,
                "term": exam.term,
                "weight": str(exam_weight),
                "percent": str(exam_pct),
                "subjects": subject_scores,
                "excluded": False,
            }
        )
    if weight_sum <= ZERO:
        return {"total": None, "grade": "", "passed": None, "lines": lines}
    total = _quantize(weighted / weight_sum)
    scale = active_grade_scale(student.school)
    grade = grade_for_percent(student.school, total)
    return {
        "total": str(total),
        "grade": grade,
        "passed": total >= scale.pass_mark,
        "pass_mark": str(scale.pass_mark),
        "lines": lines,
    }


def build_report_snapshot(student, academic_year, term):
    result = weighted_total_for_student(student, academic_year, term=term)
    co = list(
        CoScholasticGrade.objects.filter(
            school=student.school,
            student=student,
            academic_year=academic_year,
            term=term,
        ).order_by("area")
    )
    result["co_scholastic"] = [{"area": c.area, "grade": c.grade} for c in co]
    result["student"] = {
        "id": student.pk,
        "name": student.full_name,
        "admission": student.admission_number,
        "roll": student.roll_number,
        "section": student.section.label,
    }
    result["academic_year"] = academic_year
    result["term"] = term
    return result


def live_report_card(student, academic_year, term):
    return (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.REPORT_CARD,
            state=WorkItem.State.PUBLISHED,
            superseded_at__isnull=True,
            report_card__student=student,
            report_card__academic_year=academic_year,
            report_card__term=term,
        )
        .select_related("report_card")
        .order_by("-revision", "-pk")
        .first()
    )


def open_report_card(student, academic_year, term):
    return (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.REPORT_CARD,
            superseded_at__isnull=True,
            report_card__student=student,
            report_card__academic_year=academic_year,
            report_card__term=term,
        )
        .exclude(state=WorkItem.State.PUBLISHED)
        .select_related("report_card")
        .order_by("-revision", "-pk")
        .first()
    )


def ensure_report_card_draft(actor, student, academic_year, term, *, reason="Update report card"):
    if actor.role not in (User.Role.ADMIN, User.Role.COORDINATOR):
        raise PermissionDenied
    existing = open_report_card(student, academic_year, term)
    if existing is not None:
        recompute_report_card(existing)
        return existing
    live = live_report_card(student, academic_year, term)
    if live is not None:
        correction = request_correction(live, actor, reason)
        if not ReportCard.objects.filter(work_item=correction).exists():
            ReportCard.objects.create(
                school=student.school,
                work_item=correction,
                student=student,
                academic_year=academic_year,
                term=term,
            )
        recompute_report_card(correction)
        return correction
    title = f"Report card · {student.full_name} · {term} {academic_year}"
    item = create_item(
        actor=actor,
        owner=actor,
        school=student.school,
        kind=rules.REPORT_CARD,
        title=title,
        section=student.section,
        student=student,
        academic_year=academic_year,
        term=term,
    )
    recompute_report_card(item)
    return item


def recompute_report_card(item):
    card = getattr(item, "report_card", None)
    if card is None:
        return item
    snap = build_report_snapshot(card.student, card.academic_year, card.term)
    card.snapshot = snap
    card.save(update_fields=["snapshot"])
    return item


def recompute_report_cards_for_marks(item):
    """After a marks sheet is approved, refresh open/approved report cards for that section/year."""
    sheet = getattr(item, "marks_sheet", None)
    if sheet is None:
        return
    year = sheet.exam.academic_year
    term = sheet.exam.term
    students = Student.objects.filter(
        school=item.school,
        section_id=sheet.section_id,
        archived_at__isnull=True,
    )
    for student in students:
        for wi in WorkItem.objects.filter(
            kind=WorkItem.Kind.REPORT_CARD,
            superseded_at__isnull=True,
            report_card__student=student,
            report_card__academic_year=year,
            report_card__term=term,
            state__in=(
                WorkItem.State.DRAFT,
                WorkItem.State.RETURNED,
                WorkItem.State.SUBMITTED,
                WorkItem.State.APPROVED,
            ),
        ).select_related("report_card__student"):
            recompute_report_card(wi)


def save_co_scholastic(actor, student, academic_year, term, area, grade):
    section = student.section
    if not can_enter_co_scholastic(actor, section):
        raise PermissionDenied
    grade = " ".join((grade or "").split()).upper()
    if not grade or len(grade) > 8:
        raise WorkflowError("Enter a short grade such as A, B, or C.")
    if area not in CoScholasticGrade.Area.values:
        raise WorkflowError("Choose art, sports, or behaviour.")
    obj, _ = CoScholasticGrade.objects.update_or_create(
        school=student.school,
        student=student,
        academic_year=academic_year,
        term=term,
        area=area,
        defaults={"grade": grade, "entered_by": actor},
    )
    # Refresh any open report card snapshot.
    for wi in WorkItem.objects.filter(
        kind=WorkItem.Kind.REPORT_CARD,
        superseded_at__isnull=True,
        report_card__student=student,
        report_card__academic_year=academic_year,
        report_card__term=term,
    ).exclude(state=WorkItem.State.PUBLISHED):
        recompute_report_card(wi)
    return obj


def release_schedule_for(school, academic_year, term):
    return ReleaseSchedule.objects.filter(
        school=school, academic_year=academic_year, term=term
    ).first()


def parents_may_see_report_cards(school, academic_year, term, now=None):
    """True when an admin has released (or scheduled release has passed via publish)."""
    now = now or timezone.now()
    schedule = release_schedule_for(school, academic_year, term)
    if schedule is None:
        return False
    if schedule.released_at is not None:
        return True
    if schedule.release_at is not None and schedule.release_at <= now:
        return True
    return False


def set_release_schedule(actor, academic_year, term, release_at=None, release_now=False):
    if not can_release_report_cards(actor):
        raise PermissionDenied
    school = actor.school
    schedule, _ = ReleaseSchedule.objects.get_or_create(
        school=school,
        academic_year=academic_year,
        term=term,
    )
    now = timezone.now()
    if release_now:
        schedule.release_at = now
        schedule.released_at = now
        schedule.released_by = actor
        schedule.save()
        _publish_approved_report_cards(actor, academic_year, term, publish_at=None)
        return schedule
    if release_at is not None:
        schedule.release_at = release_at
        schedule.released_at = None
        schedule.released_by = actor
        schedule.save()
        _publish_approved_report_cards(actor, academic_year, term, publish_at=release_at)
        return schedule
    raise WorkflowError("Choose a release time or release now.")


def _publish_approved_report_cards(actor, academic_year, term, publish_at):
    items = WorkItem.objects.filter(
        school=actor.school,
        kind=WorkItem.Kind.REPORT_CARD,
        state=WorkItem.State.APPROVED,
        superseded_at__isnull=True,
        report_card__academic_year=academic_year,
        report_card__term=term,
    ).select_related("report_card")
    for item in items:
        publish(item, actor, publish_at=publish_at)


def visible_report_cards_for_parent(parent):
    """Published report cards for this parent's children only, after release."""
    links = ParentLink.objects.filter(school=parent.school, parent=parent).select_related(
        "student__section"
    )
    cards = []
    for link in links:
        qs = (
            WorkItem.objects.filter(
                kind=WorkItem.Kind.REPORT_CARD,
                state=WorkItem.State.PUBLISHED,
                superseded_at__isnull=True,
                report_card__student=link.student,
            )
            .select_related("report_card")
            .order_by("-report_card__academic_year", "-report_card__term", "-revision")
        )
        for item in qs:
            card = item.report_card
            if parents_may_see_report_cards(parent.school, card.academic_year, card.term):
                cards.append(item)
    return cards


def class_result_rows(exam, section):
    """Office result sheet rows from approved/live marks."""
    subjects = list(
        ExamSubject.objects.filter(exam=exam).select_related("subject").order_by("subject__name")
    )
    students = list(
        Student.objects.filter(
            school=section.school, section=section, archived_at__isnull=True
        ).order_by("roll_number", "pk")
    )
    sheets = {}
    for es in subjects:
        item = approved_or_live_marks_sheet(exam, es.subject, section)
        entries = {}
        if item is not None:
            entries = {e.student_id: e for e in item.mark_entries.all()}
        sheets[es.subject_id] = {"exam_subject": es, "entries": entries, "item": item}
    rows = []
    for student in students:
        cells = []
        for es in subjects:
            info = sheets[es.subject_id]
            entry = info["entries"].get(student.pk)
            if entry is None:
                cells.append({"status": "missing", "marks": None, "display": "—"})
            elif entry.status == MarkEntry.Status.ABSENT:
                cells.append({"status": "absent", "marks": None, "display": "Ab"})
            elif entry.status == MarkEntry.Status.EXEMPT:
                cells.append({"status": "exempt", "marks": None, "display": "Ex"})
            else:
                cells.append(
                    {
                        "status": "scored",
                        "marks": entry.marks,
                        "display": str(entry.marks),
                    }
                )
        rows.append({"student": student, "cells": cells})
    return {"subjects": subjects, "rows": rows, "exam": exam, "section": section}
