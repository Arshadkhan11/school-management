"""Read-only answers built from submitted registers.

One student's attendance, and students who are often absent. Substitutes live in cover.py.
"""

from calendar import monthrange
from datetime import date, timedelta

from django.db.models import Count, Q

from workflow.models import WorkItem

from .attendance import STATUS_LABEL, school_today
from .attendance_report import days_so_far, month_bounds
from .calendar import day_status, working_days_in_range
from .models import AttendanceMark, is_leave_only_register

ABSENCE_WINDOW_DAYS = 30
OFTEN_ABSENT_DAYS = 3
LIVE_REGISTER = {
    "work_item__kind": WorkItem.Kind.ATTENDANCE,
    "work_item__state": WorkItem.State.PUBLISHED,
    "work_item__superseded_at__isnull": True,
}


def _student_days(student, start, end):
    """Marks by day (from whichever class they were in), and the days their class had a register."""
    marks = {}
    registers = {}
    for mark in AttendanceMark.objects.filter(
        student=student, work_item__day__range=(start, end), **LIVE_REGISTER
    ).select_related("work_item"):
        marks[mark.work_item.day] = mark.status
        registers[mark.work_item.day] = mark.work_item
    for item in WorkItem.objects.filter(
        kind=WorkItem.Kind.ATTENDANCE,
        section_id=student.section_id,
        day__range=(start, end),
        state=WorkItem.State.PUBLISHED,
        superseded_at__isnull=True,
    ):
        registers.setdefault(item.day, item)
    return marks, registers


def _summary(working, marks, registers):
    """Same formula as the monthly class report."""
    counts = {status: 0 for status in AttendanceMark.Status.values}
    for day in working:
        if day in marks:
            counts[marks[day]] += 1
    leave_only = sum(
        1
        for day in working
        if day not in marks and day in registers and is_leave_only_register(registers[day])
    )
    counted = len(working) - counts["on_leave"] - leave_only
    attended = counts["present"] + counts["late"]
    return {
        **counts,
        "attended": attended,
        "counted": counted,
        "marked": sum(counts.values()),
        "percent": round(attended / counted * 100, 1) if counted > 0 else None,
    }


def month_back(first, months):
    index = first.year * 12 + first.month - 1 - months
    return date(index // 12, index % 12 + 1, 1)


def student_month(student, year, month):
    """Calendar weeks and totals for one student in one month."""
    today = school_today()
    start, end = month_bounds(year, month)
    marks, registers = _student_days(student, start, end)
    working = working_days_in_range(student.school, start, end)
    cells = []
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        if day in marks:
            code, label = marks[day], STATUS_LABEL[marks[day]]
        elif day not in working:
            code, label = "off", day_status(student.school, day)["label"]
        elif day > today:
            code, label = "future", ""
        else:
            code, label = "none", "Not marked"
        cells.append({"day": day, "code": code, "label": label, "is_today": day == today})
    padded = [None] * start.weekday() + cells
    padded += [None] * (-len(padded) % 7)
    return {
        "start": start,
        "weeks": [padded[i : i + 7] for i in range(0, len(padded), 7)],
        "summary": _summary(days_so_far(working, today, registers), marks, registers),
    }


def student_recent_months(student, months=6):
    """Totals for recent months that have at least one mark, newest first."""
    today = school_today()
    this_month = today.replace(day=1)
    first = month_back(this_month, months - 1)
    marks, registers = _student_days(student, first, today)
    working = days_so_far(working_days_in_range(student.school, first, today), today, registers)
    rows = []
    for back in range(months):
        start = month_back(this_month, back)
        end = start.replace(day=monthrange(start.year, start.month)[1])
        summary = _summary([d for d in working if start <= d <= end], marks, registers)
        if summary["marked"]:
            rows.append({"start": start, **summary})
    return rows


def often_absent(school, *, class_teacher=None):
    """Students absent on 3 or more days in the last 30, most absences first.

    Counted from submitted registers only, so a register nobody took is never held against
    a student.
    """
    today = school_today()
    marks = AttendanceMark.objects.filter(
        school=school,
        student__archived_at__isnull=True,
        work_item__day__gt=today - timedelta(days=ABSENCE_WINDOW_DAYS),
        work_item__day__lte=today,
        **LIVE_REGISTER,
    )
    if class_teacher is not None:
        marks = marks.filter(student__section__class_teacher=class_teacher)
    totals = {
        row["student"]: row
        for row in marks.values("student")
        .annotate(
            absent=Count("pk", filter=Q(status=AttendanceMark.Status.ABSENT)), marked=Count("pk")
        )
        .filter(absent__gte=OFTEN_ABSENT_DAYS)
    }
    if not totals:
        return []
    recent = {}
    for mark in (
        marks.filter(student_id__in=totals)
        .select_related("student__section")
        .order_by("-work_item__day")
    ):
        recent.setdefault(mark.student_id, []).append(mark)
    rows = []
    for pk, history in recent.items():
        streak = 0
        for mark in history:
            if mark.status != AttendanceMark.Status.ABSENT:
                break
            streak += 1
        rows.append(
            {
                "student": history[0].student,
                "absent": totals[pk]["absent"],
                "marked": totals[pk]["marked"],
                "streak": streak if streak > 1 else 0,
            }
        )
    rows.sort(key=lambda row: (-row["absent"], row["student"].full_name))
    return rows
