"""Today's class register. A section counts as sent only after the teacher saves it."""

from django.db.models import Count
from django.utils import timezone

from .models import AttendanceMark, AttendanceSheet, Section

STATUS_TONE = {
    AttendanceMark.Status.PRESENT: "ready",
    AttendanceMark.Status.ABSENT: "problem",
    AttendanceMark.Status.LATE: "attention",
}


def school_today():
    return timezone.localdate()


def sections_for_day(school):
    return (
        Section.objects.filter(school=school)
        .select_related("class_teacher__user")
        .annotate(student_count=Count("students"))
        .order_by("grade_sort", "name")
    )


def sheet_for(section, day):
    return (
        AttendanceSheet.objects.filter(section=section, day=day)
        .select_related("submitted_by")
        .first()
    )


def waiting_count(school, day, teacher=None):
    sections = Section.objects.filter(school=school).filter(students__isnull=False)
    if teacher is not None:
        sections = sections.filter(class_teacher=teacher)
    sent = AttendanceSheet.objects.filter(day=day, section__in=sections).values("section_id")
    return sections.exclude(pk__in=sent).distinct().count()


def can_mark(user, section):
    teacher = section.class_teacher
    if teacher is not None and teacher.user_id == user.id:
        return True
    return user.role == user.Role.ADMIN and teacher is None


def mark_rows(section, sheet, missing_ids=(), chosen=None):
    saved = {}
    if sheet is not None:
        saved = {mark.student_id: mark.status for mark in sheet.marks.all()}
    if chosen:
        saved.update(chosen)
    rows = []
    for student in section.students.order_by("roll_number", "full_name"):
        rows.append(
            {
                "student": student,
                "status": saved.get(student.pk, ""),
                "missing": student.pk in missing_ids,
            }
        )
    return rows


def tally(sheet):
    counts = {status: 0 for status in AttendanceMark.Status.values}
    if sheet is None:
        return counts
    for row in sheet.marks.values("status").annotate(total=Count("pk")):
        counts[row["status"]] = row["total"]
    return counts


def child_mark(student, day):
    mark = (
        AttendanceMark.objects.filter(student=student, sheet__day=day)
        .select_related("sheet")
        .first()
    )
    if mark is None:
        return {"word": "Not yet", "tone": "later", "mark": None}
    return {
        "word": mark.get_status_display(),
        "tone": STATUS_TONE[mark.status],
        "mark": mark,
    }


def posted_statuses(students, data):
    allowed = set(AttendanceMark.Status.values)
    chosen = {}
    missing = []
    for student in students:
        value = (data.get(f"status-{student.pk}") or "").strip()
        if value not in allowed:
            missing.append(student.pk)
        else:
            chosen[student.pk] = value
    return chosen, missing
