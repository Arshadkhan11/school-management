"""School day (class timings and breaks) and the subject list.

One school day is shared by every class. Changes here show for everyone straight away,
so each one is checked as a whole and recorded in the school audit.
"""

import re
from datetime import datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

from workflow.services import WorkflowError

from .calendar import record_school_audit
from .models import Period, SchoolAuditEvent, Section, Subject, Teacher, TeacherSubject, TimetableSlot
from .timetable import all_periods, lock_school_timetables

CLASS = "class"
KIND_CHOICES = (
    (CLASS, "Class"),
    (Period.BreakType.TEA, "Tea break"),
    (Period.BreakType.LUNCH, "Lunch break"),
    (Period.BreakType.OTHER, "Other break"),
)
KINDS = {value for value, _label in KIND_CHOICES}
DEFAULT_BREAK_NAME = {
    Period.BreakType.TEA: "Tea break",
    Period.BreakType.LUNCH: "Lunch break",
    Period.BreakType.OTHER: "Break",
}
ARCHIVED_NUMBER_START = 10000
RENUMBER_START = 20000
MAX_CLASSES_A_DAY = 20


def period_kind(period):
    if not period.is_break:
        return CLASS
    return period.break_type or Period.BreakType.OTHER


def parse_time(value):
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime((value or "").strip(), fmt).time()
        except ValueError:
            continue
    return None


def _in_use(**lookup):
    """Classes whose published or in-progress timetable uses this period or subject."""
    ids = TimetableSlot.objects.filter(
        work_item__superseded_at__isnull=True, section__archived_at__isnull=True, **lookup
    ).values_list("section_id", flat=True)
    return list(Section.objects.filter(pk__in=set(ids)))


def _labels(sections):
    names = [section.label for section in sections]
    if len(names) > 4:
        return f"{', '.join(names[:4])} and {len(names) - 4} more"
    return ", ".join(names)


def check_day(rows):
    """Problems with a whole school day, in plain words. Rows need name, start, end."""
    problems = []
    ready = []
    for row in rows:
        name = row["name"] or "This row"
        if not row["name"]:
            problems.append("Give every row a name.")
        if row["kind"] not in KINDS:
            problems.append(f"{name}: choose Class or a type of break.")
        if row["start"] is None or row["end"] is None:
            problems.append(f"{name}: enter a start and an end time.")
        elif row["end"] <= row["start"]:
            problems.append(f"{name}: the end time must be after the start time.")
        else:
            ready.append(row)
    ready.sort(key=lambda row: row["start"])
    for earlier, later in zip(ready, ready[1:]):
        if later["start"] < earlier["end"]:
            problems.append(
                f"{later['name'] or 'A row'} starts at {later['start']:%H:%M}, "
                f"before {earlier['name'] or 'the one above'} ends at {earlier['end']:%H:%M}."
            )
    return list(dict.fromkeys(problems))


def _payload(periods):
    return [
        {
            "name": p.name,
            "kind": period_kind(p),
            "start": f"{p.start_time:%H:%M}",
            "end": f"{p.end_time:%H:%M}",
        }
        for p in periods
    ]


@transaction.atomic
def save_school_day(school, actor, rows):
    """Save the whole day. rows: {period or None, name, kind, start, end}.

    A current period that is not in rows is removed. Order follows the start time.
    """
    lock_school_timetables(school)
    current = {p.pk: p for p in all_periods(school)}
    old = _payload(current.values())
    problems = check_day(rows)
    kept = {row["period"].pk for row in rows if row.get("period")}
    for pk, period in current.items():
        if pk not in kept:
            used = _in_use(period=period)
            if used:
                problems.append(
                    f"{period.name} cannot be removed because it has lessons in {_labels(used)}. "
                    "Clear those lessons first."
                )
    for row in rows:
        period = row.get("period")
        if period and row["kind"] != CLASS and not period.is_break:
            used = _in_use(period=period)
            if used:
                problems.append(
                    f"{period.name} cannot become a break because it has lessons in {_labels(used)}. "
                    "Clear those lessons first."
                )
    if problems:
        raise WorkflowError(" ".join(problems))

    last_archived = (
        Period.objects.filter(school=school, number__gte=ARCHIVED_NUMBER_START)
        .order_by("-number")
        .values_list("number", flat=True)
        .first()
    )
    next_archived = (last_archived or ARCHIVED_NUMBER_START - 1) + 1
    for pk, period in current.items():
        if pk in kept:
            continue
        if period.timetable_slots.exists():
            # Old timetables still point at it, so it is kept but leaves the school day.
            period.number = next_archived
            period.archived_at = timezone.now()
            period.save(update_fields=["number", "archived_at"])
            next_archived += 1
        else:
            period.delete()
    # Numbers are unique per school, so move everything out of the way before renumbering.
    for offset, pk in enumerate(kept):
        Period.objects.filter(pk=pk).update(number=RENUMBER_START + offset)
    for number, row in enumerate(sorted(rows, key=lambda r: r["start"]), start=1):
        period = row.get("period") or Period(school=school)
        period.number = number
        period.name = row["name"]
        period.start_time = row["start"]
        period.end_time = row["end"]
        period.is_break = row["kind"] != CLASS
        period.break_type = "" if row["kind"] == CLASS else row["kind"]
        period.save()
    saved = all_periods(school)
    new = _payload(saved)
    if new != old:
        record_school_audit(
            school,
            actor,
            SchoolAuditEvent.Action.SETTINGS_CHANGE,
            note="School day timings changed.",
            old_value={"school_day": old},
            new_value={"school_day": new},
        )
    return saved


def plan_school_day(*, first_start, classes, minutes, tea_after, tea_minutes, lunch_after, lunch_minutes):
    """Work out a full day from a few answers. A break "after class 0" means no such break."""
    if first_start is None:
        raise WorkflowError("Enter the time the first class starts.")
    if not 1 <= classes <= MAX_CLASSES_A_DAY:
        raise WorkflowError(f"Enter between 1 and {MAX_CLASSES_A_DAY} classes a day.")
    if not 5 <= minutes <= 240:
        raise WorkflowError("A class must be between 5 and 240 minutes long.")
    if tea_after and tea_after == lunch_after:
        raise WorkflowError("Tea break and lunch break cannot come after the same class.")
    breaks = {}
    for kind, after, length in (
        (Period.BreakType.TEA, tea_after, tea_minutes),
        (Period.BreakType.LUNCH, lunch_after, lunch_minutes),
    ):
        if not after:
            continue
        if after >= classes:
            raise WorkflowError(f"{DEFAULT_BREAK_NAME[kind]} must come before the last class.")
        if not 5 <= length <= 240:
            raise WorkflowError(f"{DEFAULT_BREAK_NAME[kind]} must be between 5 and 240 minutes long.")
        breaks[after] = (kind, length)
    clock = datetime.combine(datetime(2000, 1, 1), first_start)
    midnight = datetime.combine(datetime(2000, 1, 2), time(0, 0))
    rows = []

    def add(name, kind, length):
        nonlocal clock
        end = clock + timedelta(minutes=length)
        if end >= midnight:
            raise WorkflowError("This day would run past midnight. Use fewer or shorter classes.")
        rows.append(
            {"period": None, "name": name, "kind": kind, "start": clock.time(), "end": end.time()}
        )
        clock = end

    for number in range(1, classes + 1):
        add(f"Period {number}", CLASS, minutes)
        if number in breaks:
            kind, length = breaks[number]
            add(DEFAULT_BREAK_NAME[kind], kind, length)
    return rows


# --- Subjects -------------------------------------------------------------------


def current_subjects(school):
    return Subject.objects.filter(school=school, archived_at__isnull=True)


def _clean(text):
    return " ".join((text or "").split())


def _free_code(school, name):
    """Short code from the name: Mathematics → MATH, then MATH2 if that is taken."""
    base = re.sub(r"[^A-Z0-9]", "", name.upper())[:4] or "SUBJ"
    taken = {code.upper() for code in Subject.objects.filter(school=school).values_list("code", flat=True)}
    code, number = base, 2
    while code in taken:
        code = f"{base}{number}"
        number += 1
    return code


def _check_subject(school, name, code, *, exclude=None):
    if not name:
        raise WorkflowError("Enter a subject name.")
    if len(name) > 120:
        raise WorkflowError("That subject name is too long.")
    if len(code) > 32:
        raise WorkflowError("That short code is too long.")
    others = Subject.objects.filter(school=school)
    if exclude is not None:
        others = others.exclude(pk=exclude.pk)
    if others.filter(name__iexact=name, archived_at__isnull=True).exists():
        raise WorkflowError(f"{name} is already on the list.")
    if code and others.filter(code__iexact=code).exists():
        raise WorkflowError(f"The short code {code} is already used by another subject.")


@transaction.atomic
def add_subjects(school, names):
    """Add any number of subjects. One that was removed before comes back with its history."""
    names = list(dict.fromkeys(name for name in (_clean(n) for n in names) if name))
    if not names:
        raise WorkflowError("Enter at least one subject name.")
    added = []
    for name in names:
        old = Subject.objects.filter(
            school=school, name__iexact=name, archived_at__isnull=False
        ).first()
        _check_subject(school, name, "")
        if old is not None:
            old.archived_at = None
            old.save(update_fields=["archived_at"])
            added.append(old)
            continue
        added.append(Subject.objects.create(school=school, name=name, code=_free_code(school, name)))
    return added


@transaction.atomic
def update_subject(subject, *, name, code, teacher_ids):
    name = _clean(name)
    code = _clean(code).upper() or subject.code
    _check_subject(subject.school, name, code, exclude=subject)
    subject.name = name
    subject.code = code
    subject.save(update_fields=["name", "code"])
    teachers = {
        t.pk: t for t in Teacher.objects.filter(school=subject.school, archived_at__isnull=True)
    }
    wanted = {pk for pk in teacher_ids if pk in teachers}
    links = TeacherSubject.objects.filter(school=subject.school, subject=subject)
    links.filter(teacher_id__in=teachers.keys() - wanted).delete()
    have = set(links.values_list("teacher_id", flat=True))
    for pk in wanted - have:
        TeacherSubject.objects.create(school=subject.school, teacher=teachers[pk], subject=subject)
    return subject


@transaction.atomic
def remove_subject(subject):
    used = _in_use(subject=subject)
    if used:
        raise WorkflowError(
            f"{subject.name} cannot be removed because it has lessons in {_labels(used)}. "
            "Change those lessons first."
        )
    # Kept, not deleted: old timetables and exam marks may still point at it.
    subject.archived_at = timezone.now()
    subject.save(update_fields=["archived_at"])
