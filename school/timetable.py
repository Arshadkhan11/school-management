"""Timetable domain: periods, subjects, slots, clash checks, live version helpers.

State changes go through workflow.services. This module owns the grid data and
clash rules. Substitutions and per-class bells are left as extension points.
"""

from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q

from workflow import rules
from workflow.models import WorkItem
from workflow.services import WorkflowError, create_item, request_correction

from .calendar import WEEKDAY_LABELS, day_status, school_settings
from .models import Period, Section, Subject, Teacher, TeacherSubject, TimetableSlot, User

# Weekdays that may appear on a grid before applying weekly offs (Mon–Sat).
DEFAULT_GRID_WEEKDAYS = (0, 1, 2, 3, 4, 5)


def live_timetable(section):
    """The live published timetable for this section. One place for everyone."""
    return (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.TIMETABLE,
            section=section,
            state=WorkItem.State.PUBLISHED,
            superseded_at__isnull=True,
        )
        .select_related("submitted_by", "created_by", "section", "approved_by")
        .prefetch_related(
            "timetable_slots__period",
            "timetable_slots__subject",
            "timetable_slots__teacher__user",
        )
        .order_by("-revision", "-pk")
        .first()
    )


def open_timetable_for(section):
    """Draft / returned / submitted / approved correction still in flight."""
    return (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.TIMETABLE,
            section=section,
            superseded_at__isnull=True,
        )
        .exclude(state=WorkItem.State.PUBLISHED)
        .select_related("submitted_by", "created_by", "supersedes")
        .prefetch_related(
            "timetable_slots__period",
            "timetable_slots__subject",
            "timetable_slots__teacher__user",
        )
        .order_by("-revision", "-pk")
        .first()
    )


def editor_timetable(section):
    """Item the office is editing: open draft/correction, else None (caller may open)."""
    return open_timetable_for(section) or live_timetable(section)


def ensure_timetable_draft(actor, section, *, reason="Update timetable"):
    """Open a draft for this section: new item, or a correction of the live one."""
    if getattr(section, "archived_at", None) is not None:
        raise WorkflowError("This section is archived.")
    existing = open_timetable_for(section)
    if existing is not None:
        return existing
    live = live_timetable(section)
    if live is not None:
        return request_correction(live, actor, reason)
    title = f"{section.label} timetable"
    return create_item(
        actor=actor,
        owner=actor,
        school=section.school,
        kind=rules.TIMETABLE,
        title=title,
        section=section,
    )


def working_weekdays(school):
    """Weekdays that appear on the timetable grid (school weekly offs removed)."""
    offs = set(school_settings(school).weekly_off_weekdays())
    return [d for d in DEFAULT_GRID_WEEKDAYS if d not in offs]


def weekday_label(weekday):
    return WEEKDAY_LABELS[weekday] if 0 <= weekday < 7 else str(weekday)


def assignable_periods(school):
    return list(Period.objects.filter(school=school, is_break=False).order_by("number"))


def all_periods(school):
    return list(Period.objects.filter(school=school).order_by("number"))


def slots_by_key(item):
    """Map (weekday, period_id) → TimetableSlot for one work item."""
    return {(s.weekday, s.period_id): s for s in item.timetable_slots.all()}


def grid_rows(periods, weekdays, keyed_slots):
    """Nested rows for templates: [{period, cells: [{day, label, slot}, ...]}, ...]."""
    rows = []
    for period in periods:
        cells = []
        for day in weekdays:
            cells.append(
                {
                    "day": day,
                    "label": weekday_label(day),
                    "slot": keyed_slots.get((day, period.pk)),
                }
            )
        rows.append({"period": period, "cells": cells})
    return rows


def _relevant_items_for_clash(school, exclude_item=None):
    """Live and pending timetable versions that can clash."""
    qs = WorkItem.objects.filter(
        school=school,
        kind=WorkItem.Kind.TIMETABLE,
        superseded_at__isnull=True,
    ).filter(
        Q(state=WorkItem.State.PUBLISHED)
        | Q(state__in=rules.OPEN_CORRECTION)
    )
    if exclude_item is not None:
        qs = qs.exclude(pk=exclude_item.pk)
        if exclude_item.supersedes_id:
            # The live row being corrected is superseded only after publish;
            # while editing, still clash against other sections' live/pending,
            # but not against the predecessor we are replacing for the same section.
            qs = qs.exclude(pk=exclude_item.supersedes_id)
    return qs


def find_clashes(school, *, section, weekday, period, teacher, exclude_item=None):
    """Return human-readable clash messages for one proposed cell (may be empty)."""
    messages = []
    if period.is_break:
        messages.append(f"{period.name} is a break and cannot hold a subject.")
        return messages

    items = _relevant_items_for_clash(school, exclude_item=exclude_item)
    item_ids = list(items.values_list("pk", flat=True))
    if not item_ids:
        return messages

    section_hit = (
        TimetableSlot.objects.filter(
            school=school,
            work_item_id__in=item_ids,
            section_id=section.pk,
            weekday=weekday,
            period=period,
        )
        .select_related("subject", "period")
        .first()
    )
    if section_hit is not None:
        messages.append(
            f"{section.label} already has {section_hit.subject.name} in "
            f"{period.name} on {weekday_label(weekday)}."
        )

    teacher_hit = (
        TimetableSlot.objects.filter(
            school=school,
            work_item_id__in=item_ids,
            teacher=teacher,
            weekday=weekday,
            period=period,
        )
        .select_related("section", "period", "teacher__user")
        .first()
    )
    if teacher_hit is not None:
        name = teacher_hit.teacher.user.full_name
        messages.append(
            f"{name} already teaches {teacher_hit.section.label} in "
            f"{period.name} on {weekday_label(weekday)}."
        )
    return messages


def validate_slot_batch(school, section, entries, exclude_item=None):
    """Validate a full grid. entries: list of dicts with weekday, period, subject, teacher."""
    errors = []
    seen_section = set()
    seen_teacher = set()
    for entry in entries:
        period = entry["period"]
        weekday = entry["weekday"]
        teacher = entry["teacher"]
        if period.is_break:
            errors.append(f"{period.name} is a break and cannot hold a subject.")
            continue
        key_s = (weekday, period.pk)
        if key_s in seen_section:
            errors.append(
                f"{section.label} cannot have two subjects in "
                f"{period.name} on {weekday_label(weekday)}."
            )
        seen_section.add(key_s)
        key_t = (teacher.pk, weekday, period.pk)
        if key_t in seen_teacher:
            errors.append(
                f"{teacher.user.full_name} is listed twice in "
                f"{period.name} on {weekday_label(weekday)}."
            )
        seen_teacher.add(key_t)
        errors.extend(
            find_clashes(
                school,
                section=section,
                weekday=weekday,
                period=period,
                teacher=teacher,
                exclude_item=exclude_item,
            )
        )
    # Deduplicate while preserving order
    out = []
    for msg in errors:
        if msg not in out:
            out.append(msg)
    return out


@transaction.atomic
def save_timetable_slots(item, actor, entries):
    """Replace all slots on a draft/returned timetable after clash checks."""
    from school import access
    from workflow.services import _lock, _record, _require_full, _values
    from workflow.models import AuditEvent

    if item.kind != rules.TIMETABLE:
        raise WorkflowError("Only a timetable can hold class slots.")
    item = _lock(item)
    _require_full(item.school)
    if not access.can_edit_work_item(actor, item):
        raise PermissionDenied
    if item.state not in rules.OPEN_FOR_AUTHOR or item.superseded_at is not None:
        raise WorkflowError(
            f"You cannot edit this timetable while it is {item.get_state_display().lower()}."
        )
    section = item.section
    if section is None:
        raise WorkflowError("This timetable needs a section.")
    clashes = validate_slot_batch(item.school, section, entries, exclude_item=item)
    if clashes:
        raise WorkflowError(" ".join(clashes))

    old_count = item.timetable_slots.count()
    item.timetable_slots.all().delete()
    for entry in entries:
        TimetableSlot.objects.create(
            school=item.school,
            work_item=item,
            section=section,
            weekday=entry["weekday"],
            period=entry["period"],
            subject=entry["subject"],
            teacher=entry["teacher"],
        )
    before = item.state
    item.save(update_fields=["updated_at", "lock_version"])
    _record(
        item,
        actor,
        AuditEvent.Action.EDIT,
        before,
        {"slots": old_count},
        {"slots": len(entries)},
        "Timetable slots updated.",
    )
    return item


def copy_timetable_slots(source_item, dest_item):
    """Copy slots from one timetable WorkItem onto another (same school/section)."""
    bulk = [
        TimetableSlot(
            school=dest_item.school,
            work_item=dest_item,
            section_id=slot.section_id,
            weekday=slot.weekday,
            period_id=slot.period_id,
            subject_id=slot.subject_id,
            teacher_id=slot.teacher_id,
        )
        for slot in source_item.timetable_slots.all()
    ]
    if bulk:
        TimetableSlot.objects.bulk_create(bulk)


def teacher_week_slots(teacher, weekdays=None):
    """Live slots for one teacher across all sections."""
    qs = TimetableSlot.objects.filter(
        school=teacher.school,
        teacher=teacher,
        work_item__kind=WorkItem.Kind.TIMETABLE,
        work_item__state=WorkItem.State.PUBLISHED,
        work_item__superseded_at__isnull=True,
    ).select_related("section", "period", "subject", "teacher__user")
    if weekdays is not None:
        qs = qs.filter(weekday__in=list(weekdays))
    return list(qs.order_by("weekday", "period__number"))


def section_week_slots(section):
    item = live_timetable(section)
    if item is None:
        return [], None
    return list(
        item.timetable_slots.select_related("period", "subject", "teacher__user").order_by(
            "weekday", "period__number"
        )
    ), item


def today_slots_for_section(section, day):
    """Slots for one calendar day, or a 'No school' marker from the calendar."""
    status = day_status(section.school, day)
    if not status["working"]:
        return {"no_school": True, "label": status["label"], "slots": [], "item": None}
    slots, item = section_week_slots(section)
    weekday = day.weekday()
    return {
        "no_school": False,
        "label": status["label"],
        "slots": [s for s in slots if s.weekday == weekday],
        "item": item,
    }


def today_slots_for_teacher(teacher, day):
    status = day_status(teacher.school, day)
    if not status["working"]:
        return {"no_school": True, "label": status["label"], "slots": []}
    weekday = day.weekday()
    slots = teacher_week_slots(teacher, weekdays=[weekday])
    return {"no_school": False, "label": status["label"], "slots": slots}


def can_manage_timetable_setup(user):
    return (
        user.is_authenticated
        and user.school_id is not None
        and user.role in (User.Role.ADMIN, User.Role.COORDINATOR)
    )


def can_view_office_timetable(user):
    return (
        user.is_authenticated
        and user.school_id is not None
        and user.role
        in (
            User.Role.ADMIN,
            User.Role.COORDINATOR,
            User.Role.MANAGEMENT,
        )
    )


def pending_timetable_reviews(school):
    return (
        WorkItem.objects.filter(
            school=school,
            kind=WorkItem.Kind.TIMETABLE,
            state=WorkItem.State.SUBMITTED,
            superseded_at__isnull=True,
        )
        .select_related("section", "submitted_by", "created_by")
        .order_by("submitted_at", "pk")
    )
