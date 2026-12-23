"""School calendar: weekly offs, holidays, special working days.

`is_working_day(school, date)` is the only place that answers whether a register
may exist for that day.
"""

from datetime import date, timedelta

from django.db import transaction

from .models import CalendarEntry, SchoolAuditEvent, SchoolSettings, default_weekly_offs


WEEKDAY_LABELS = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)


def school_settings(school):
    settings, _created = SchoolSettings.objects.get_or_create(school=school)
    return settings


def _entries_covering(school, day):
    return list(
        CalendarEntry.objects.filter(
            school=school,
            start_date__lte=day,
            end_date__gte=day,
        ).order_by("pk")
    )


def day_status(school, day):
    """Working-day status for one date.

    Returns dict: working (bool), reason ('working'|'holiday'|'weekly_off'),
    label (human), entry (CalendarEntry or None for holiday name).
    """
    entries = _entries_covering(school, day)
    special = next((e for e in entries if e.entry_type == CalendarEntry.EntryType.SPECIAL_WORKING), None)
    if special is not None:
        return {
            "working": True,
            "reason": "special_working",
            "label": special.name or "Special working day",
            "entry": special,
        }
    holiday = next((e for e in entries if e.entry_type == CalendarEntry.EntryType.HOLIDAY), None)
    if holiday is not None:
        return {
            "working": False,
            "reason": "holiday",
            "label": holiday.name or "Holiday",
            "entry": holiday,
        }
    settings = school_settings(school)
    if day.weekday() in settings.weekly_off_weekdays():
        return {
            "working": False,
            "reason": "weekly_off",
            "label": "Weekly off",
            "entry": None,
        }
    return {"working": True, "reason": "working", "label": "Working day", "entry": None}


def is_working_day(school, day):
    """True when attendance may be taken for this school on this date."""
    return day_status(school, day)["working"]


def working_days_in_range(school, start, end):
    """Inclusive list of working dates from start through end. Same rules as day_status."""
    if end < start:
        return []
    entries = list(
        CalendarEntry.objects.filter(school=school, start_date__lte=end, end_date__gte=start)
    )
    offs = set(school_settings(school).weekly_off_weekdays())
    days = []
    cursor = start
    while cursor <= end:
        kinds = {e.entry_type for e in entries if e.start_date <= cursor <= e.end_date}
        if CalendarEntry.EntryType.SPECIAL_WORKING in kinds or (
            CalendarEntry.EntryType.HOLIDAY not in kinds and cursor.weekday() not in offs
        ):
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def record_school_audit(school, actor, action, *, note="", old_value=None, new_value=None):
    return SchoolAuditEvent.objects.create(
        school=school,
        actor=actor,
        action=action,
        note=note,
        old_value=old_value,
        new_value=new_value,
    )


def entry_payload(entry):
    return {
        "id": entry.pk,
        "name": entry.name,
        "entry_type": entry.entry_type,
        "start_date": entry.start_date.isoformat(),
        "end_date": entry.end_date.isoformat(),
    }


def create_calendar_entry(school, actor, *, name, entry_type, start_date, end_date=None):
    end_date = end_date or start_date
    with transaction.atomic():
        entry = CalendarEntry(
            school=school,
            name=name,
            entry_type=entry_type,
            start_date=start_date,
            end_date=end_date,
        )
        entry.save()
        record_school_audit(
            school,
            actor,
            SchoolAuditEvent.Action.CALENDAR_CREATE,
            note=f"Added {entry.get_entry_type_display()}: {entry.name}",
            new_value=entry_payload(entry),
        )
        return entry


def update_calendar_entry(entry, actor, *, name, entry_type, start_date, end_date=None):
    end_date = end_date or start_date
    with transaction.atomic():
        old = entry_payload(entry)
        entry.name = name
        entry.entry_type = entry_type
        entry.start_date = start_date
        entry.end_date = end_date
        entry.save()
        record_school_audit(
            entry.school,
            actor,
            SchoolAuditEvent.Action.CALENDAR_EDIT,
            note=f"Changed calendar entry: {entry.name}",
            old_value=old,
            new_value=entry_payload(entry),
        )
        return entry


def delete_calendar_entry(entry, actor):
    with transaction.atomic():
        old = entry_payload(entry)
        school = entry.school
        name = entry.name
        entry.delete()
        record_school_audit(
            school,
            actor,
            SchoolAuditEvent.Action.CALENDAR_DELETE,
            note=f"Removed calendar entry: {name}",
            old_value=old,
        )


def parse_bulk_dates(text):
    """Parse pasted dates or short CSV lines into (date, optional end, optional name, optional type).

    Accepted lines:
      2026-01-26
      2026-01-26,Republic Day
      2026-01-26,2026-01-26,Republic Day,holiday
      2026-10-20,2026-10-22,Diwali,holiday
    Blank lines and lines starting with # are skipped.
    """
    rows = []
    errors = []
    for index, raw in enumerate((text or "").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        try:
            start = date.fromisoformat(parts[0])
        except ValueError:
            errors.append(f"Line {index}: start with a date like 2026-01-26.")
            continue
        end = start
        name = ""
        entry_type = CalendarEntry.EntryType.HOLIDAY
        if len(parts) == 2:
            # date,name  OR  date,date
            try:
                end = date.fromisoformat(parts[1])
            except ValueError:
                name = parts[1]
        elif len(parts) >= 3:
            try:
                end = date.fromisoformat(parts[1])
                name = parts[2]
            except ValueError:
                name = parts[1]
                if len(parts) >= 3 and parts[2] in CalendarEntry.EntryType.values:
                    entry_type = parts[2]
            if len(parts) >= 4 and parts[3] in CalendarEntry.EntryType.values:
                entry_type = parts[3]
            elif len(parts) >= 3 and parts[2] in CalendarEntry.EntryType.values and not name:
                entry_type = parts[2]
        if end < start:
            errors.append(f"Line {index}: end date is before the start date.")
            continue
        if not name:
            name = start.isoformat()
        rows.append(
            {
                "start_date": start,
                "end_date": end,
                "name": name,
                "entry_type": entry_type,
            }
        )
    return rows, errors


def bulk_add_calendar_entries(school, actor, text):
    rows, errors = parse_bulk_dates(text)
    if errors:
        return [], errors
    created = []
    with transaction.atomic():
        for row in rows:
            created.append(
                create_calendar_entry(
                    school,
                    actor,
                    name=row["name"],
                    entry_type=row["entry_type"],
                    start_date=row["start_date"],
                    end_date=row["end_date"],
                )
            )
    return created, []


def update_weekly_offs(school, actor, weekdays):
    settings = school_settings(school)
    cleaned = []
    for item in weekdays or []:
        day = int(item)
        if 0 <= day <= 6 and day not in cleaned:
            cleaned.append(day)
    if not cleaned:
        cleaned = default_weekly_offs()
    old = settings.weekly_off_weekdays()
    if old == cleaned:
        return settings
    with transaction.atomic():
        settings.weekly_offs = cleaned
        settings.save(update_fields=["weekly_offs"])
        record_school_audit(
            school,
            actor,
            SchoolAuditEvent.Action.SETTINGS_CHANGE,
            note="Weekly days off changed.",
            old_value={"weekly_offs": old},
            new_value={"weekly_offs": cleaned},
        )
    return settings


def seed_holidays(school, year=None):
    """Demo holidays for a school year. Safe to call when none exist yet."""
    year = year or date.today().year
    samples = [
        (date(year, 1, 26), date(year, 1, 26), "Republic Day", CalendarEntry.EntryType.HOLIDAY),
        (date(year, 8, 15), date(year, 8, 15), "Independence Day", CalendarEntry.EntryType.HOLIDAY),
        (date(year, 10, 2), date(year, 10, 2), "Gandhi Jayanti", CalendarEntry.EntryType.HOLIDAY),
        (date(year, 11, 14), date(year, 11, 14), "Children's Day event", CalendarEntry.EntryType.EVENT),
        (date(year, 12, 25), date(year, 12, 25), "Christmas", CalendarEntry.EntryType.HOLIDAY),
    ]
    created = []
    for start, end, name, entry_type in samples:
        if CalendarEntry.objects.filter(school=school, name=name, start_date=start).exists():
            continue
        entry = CalendarEntry(
            school=school,
            name=name,
            entry_type=entry_type,
            start_date=start,
            end_date=end,
        )
        entry.save()
        created.append(entry)
    return created
