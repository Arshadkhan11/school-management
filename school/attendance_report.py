"""Monthly attendance report from live registers only."""

import csv
import io
from calendar import monthrange
from datetime import date, timedelta

from django.db.models import Prefetch

from workflow.models import WorkItem

from .attendance import STATUS_LABEL, active_students, school_today
from .calendar import day_status, is_working_day, record_school_audit, working_days_in_range
from .models import AttendanceMark, SchoolAuditEvent, is_leave_only_register


PERCENT_NOTE = (
    "Attendance % = (present + late) ÷ (working days so far − approved leave days − "
    "days opened for leave only with no mark for this student). "
    "Days still to come are not counted, and today counts once its register is submitted. "
    "Approved leave is On leave. Leave-only registers leave classmates Not marked "
    "and do not count those classmates in the denominator for that day."
)


def month_bounds(year, month):
    last = monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last)


def days_so_far(working, today, days_with_register):
    """Working days that can fairly count: past days, and today once its register is live."""
    return [day for day in working if day < today or (day == today and day in days_with_register)]


def live_registers_for_month(section, year, month):
    start, end = month_bounds(year, month)
    items = (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.ATTENDANCE,
            section=section,
            day__gte=start,
            day__lte=end,
            state=WorkItem.State.PUBLISHED,
            superseded_at__isnull=True,
        )
        .prefetch_related(
            Prefetch(
                "attendance_marks",
                queryset=AttendanceMark.objects.select_related("student"),
            )
        )
        .order_by("day")
    )
    return {item.day: item for item in items}


def build_monthly_report(section, year, month):
    """Summary + day grid for one section. Live registers only."""
    start, end = month_bounds(year, month)
    live_by_day = live_registers_for_month(section, year, month)
    working = days_so_far(
        working_days_in_range(section.school, start, end), school_today(), live_by_day
    )
    counted_days = set(working)
    without_register = [day for day in working if day not in live_by_day]
    students = list(active_students(section))
    days = []
    cursor = start
    while cursor <= end:
        days.append(cursor)
        cursor += timedelta(days=1)
    off_label = {
        day: day_status(section.school, day)["label"]
        for day in days
        if not is_working_day(section.school, day)
    }

    rows = []
    for student in students:
        present = absent = late = on_leave = 0
        leave_only_unmarked = 0
        grid = []
        for day in days:
            if day in off_label:
                cell = {"code": "off", "label": off_label[day], "tone": "later"}
            else:
                item = live_by_day.get(day)
                if item is None:
                    cell = {"code": "none", "label": "Not marked", "tone": "later"}
                else:
                    mark = next(
                        (m for m in item.attendance_marks.all() if m.student_id == student.pk),
                        None,
                    )
                    if mark is None:
                        cell = {"code": "none", "label": "Not marked", "tone": "later"}
                        if is_leave_only_register(item):
                            # Leave approved ahead of time opens registers on days still to come.
                            if day in counted_days:
                                leave_only_unmarked += 1
                            cell = {
                                "code": "leave_only",
                                "label": "Not marked",
                                "tone": "later",
                            }
                    else:
                        cell = {
                            "code": mark.status,
                            "label": STATUS_LABEL.get(mark.status, mark.status),
                            "tone": mark.status,
                        }
                        if day not in counted_days:
                            pass  # Shown in the grid, but not in the totals yet.
                        elif mark.status == AttendanceMark.Status.PRESENT:
                            present += 1
                        elif mark.status == AttendanceMark.Status.ABSENT:
                            absent += 1
                        elif mark.status == AttendanceMark.Status.LATE:
                            late += 1
                        elif mark.status == AttendanceMark.Status.ON_LEAVE:
                            on_leave += 1
            grid.append({"day": day, **cell})
        marked = present + absent + late + on_leave
        # (present + late) / (working − on_leave − leave-only unmarked for this student).
        working_count = len(working)
        denom = working_count - on_leave - leave_only_unmarked
        attended = present + late
        percent = round((attended / denom) * 100, 1) if denom > 0 else 0.0
        rows.append(
            {
                "student": student,
                "working_days": working_count,
                "present": present,
                "absent": absent,
                "late": late,
                "on_leave": on_leave,
                "leave_only_unmarked": leave_only_unmarked,
                "effective_days": denom,
                "marked_days": marked,
                "percent": percent,
                "grid": grid,
            }
        )
    return {
        "section": section,
        "year": year,
        "month": month,
        "start": start,
        "end": end,
        "days": days,
        "working_days": working,
        "days_without_register": without_register,
        "percent_note": PERCENT_NOTE,
        "rows": rows,
    }


def report_csv(report):
    """UTF-8 CSV with BOM for Excel."""
    buffer = io.StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer)
    header = [
        "Admission number",
        "Roll",
        "Student",
        "Working days",
        "Present",
        "Absent",
        "Late",
        "On leave",
        "Attendance %",
    ]
    for day in report["days"]:
        header.append(day.isoformat())
    writer.writerow(header)
    for row in report["rows"]:
        line = [
            row["student"].admission_number,
            row["student"].roll_number,
            row["student"].full_name,
            row["working_days"],
            row["present"],
            row["absent"],
            row["late"],
            row["on_leave"],
            f"{row['percent']}",
        ]
        for cell in row["grid"]:
            if cell["code"] == "off":
                line.append("Off")
            elif cell["code"] == "none":
                line.append("Not marked")
            else:
                line.append(cell["label"])
        writer.writerow(line)
    return buffer.getvalue()


def audit_report_export(school, actor, section, year, month):
    record_school_audit(
        school,
        actor,
        SchoolAuditEvent.Action.REPORT_EXPORT,
        note=f"Exported attendance report for {section.label} {year}-{month:02d}",
        new_value={
            "section_id": section.pk,
            "section": section.label,
            "year": year,
            "month": month,
        },
    )
