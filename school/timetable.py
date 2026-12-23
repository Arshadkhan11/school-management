"""Timetable domain: periods, subjects, slots, clash checks, live version helpers.

State changes go through workflow.services. This module owns the grid data and
clash rules. Substitutes for one day live in cover.py.
"""

from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q

from workflow import rules
from workflow.models import WorkItem
from workflow.services import WorkflowError, create_item, request_correction

from .calendar import WEEKDAY_LABELS, day_status, school_settings
from .models import Period, SchoolSettings, Section, Teacher, TeacherSubject, TimetableSlot, User

# Every weekday can hold lessons. The school's weekly offs decide which ones do,
# so a school that closes on Friday and opens on Sunday works too.
DEFAULT_GRID_WEEKDAYS = tuple(range(7))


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
    return list(Period.objects.filter(school=school, is_break=False, archived_at__isnull=True).order_by("number"))


def all_periods(school):
    return list(
        Period.objects.filter(school=school, archived_at__isnull=True).order_by("number")
    )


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


def _relevant_items_for_clash(school, exclude_item=None, replaced=()):
    """Live and pending timetable versions that can clash.

    `replaced` holds ids of live versions that go out in the same step, so they cannot clash.
    """
    qs = WorkItem.objects.filter(
        school=school,
        kind=WorkItem.Kind.TIMETABLE,
        superseded_at__isnull=True,
        section__archived_at__isnull=True,
    ).filter(
        Q(state=WorkItem.State.PUBLISHED)
        | Q(state__in=rules.OPEN_CORRECTION)
    )
    if replaced:
        qs = qs.exclude(pk__in=list(replaced))
    if exclude_item is not None:
        qs = qs.exclude(pk=exclude_item.pk)
        if exclude_item.supersedes_id:
            # The live row being corrected is superseded only after publish;
            # while editing, still clash against other sections' live/pending,
            # but not against the predecessor we are replacing for the same section.
            qs = qs.exclude(pk=exclude_item.supersedes_id)
    return qs


def find_clashes(school, *, section, weekday, period, teacher, exclude_item=None, replaced=()):
    """Return human-readable clash messages for one proposed cell (may be empty)."""
    messages = []
    if period.is_break:
        messages.append(f"{period.name} is a break and cannot hold a subject.")
        return messages

    items = _relevant_items_for_clash(school, exclude_item=exclude_item, replaced=replaced)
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
        .select_related("section", "period", "teacher__user", "work_item")
        .first()
    )
    if teacher_hit is not None:
        name = teacher_hit.teacher.user.full_name
        waiting = teacher_hit.work_item.state != WorkItem.State.PUBLISHED
        messages.append(
            f"{name} already teaches {teacher_hit.section.label} in "
            f"{period.name} on {weekday_label(weekday)}"
            f"{' (in a timetable that is not published yet)' if waiting else ''}."
        )
    return messages


def validate_slot_batch(school, section, entries, exclude_item=None, replaced=()):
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
                replaced=replaced,
            )
        )
    # Deduplicate while preserving order
    out = []
    for msg in errors:
        if msg not in out:
            out.append(msg)
    return out


def lock_school_timetables(school):
    """One timetable change at a time per school, so two people cannot book one teacher twice."""
    settings_row = school_settings(school)
    SchoolSettings.objects.select_for_update().get(pk=settings_row.pk)


@transaction.atomic
def save_timetable_slots(item, actor, entries):
    """Replace all slots on a draft/returned timetable after clash checks."""
    from school import access
    from workflow.services import _lock, _record, _require_full, _values
    from workflow.models import AuditEvent

    if item.kind != rules.TIMETABLE:
        raise WorkflowError("Only a timetable can hold class slots.")
    lock_school_timetables(item.school)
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
        section__archived_at__isnull=True,
    ).select_related("section__class_teacher", "period", "subject", "teacher__user")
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
    """Slots for one calendar day, or a 'No school' marker from the calendar.

    Each slot carries `substitute`: the teacher booked for that day, or None.
    """
    from .cover import cover_by_lesson

    status = day_status(section.school, day)
    if not status["working"]:
        return {"no_school": True, "label": status["label"], "slots": [], "item": None}
    slots, item = section_week_slots(section)
    today = [s for s in slots if s.weekday == day.weekday()]
    booked = cover_by_lesson(section.school, day)
    for slot in today:
        booking = booked.get((slot.section_id, slot.period_id))
        slot.substitute = booking.substitute if booking else None
    return {"no_school": False, "label": status["label"], "slots": today, "item": item}


def today_slots_for_teacher(teacher, day):
    """Their own lessons (with any substitute), plus lessons they cover, marked `covering`."""
    from .cover import cover_by_lesson

    status = day_status(teacher.school, day)
    if not status["working"]:
        return {"no_school": True, "label": status["label"], "slots": []}
    slots = teacher_week_slots(teacher, weekdays=[day.weekday()])
    booked = cover_by_lesson(teacher.school, day)
    for slot in slots:
        booking = booked.get((slot.section_id, slot.period_id))
        slot.substitute = booking.substitute if booking else None
    slots += [
        {"section": b.section, "period": b.period, "subject": b.subject, "covering": b.absent_teacher}
        for b in booked.values()
        if b.substitute_id == teacher.pk
    ]
    slots.sort(key=lambda s: (s["period"] if isinstance(s, dict) else s.period).number)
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


# --- One lesson at a time -------------------------------------------------------


def _open_for_edit(section, actor):
    """Lock this section's draft for one change. Opens a draft only when there is none."""
    from school import access
    from workflow.services import _lock, _require_full

    lock_school_timetables(section.school)
    item = _lock(ensure_timetable_draft(actor, section))
    _require_full(item.school)
    if not access.can_edit_work_item(actor, item):
        raise PermissionDenied
    if item.state not in rules.OPEN_FOR_AUTHOR or item.superseded_at is not None:
        raise WorkflowError(
            "This timetable is waiting for approval. It can be changed once it is approved or sent back."
        )
    return item


def _lesson_text(slot):
    return f"{slot.subject.name} · {slot.teacher.user.full_name}" if slot else "Free"


def _record_edit(item, actor, old, new, note):
    from workflow.models import AuditEvent
    from workflow.services import _record

    item.save(update_fields=["updated_at", "lock_version"])
    _record(item, actor, AuditEvent.Action.EDIT, item.state, old, new, note)


@transaction.atomic
def set_lesson(section, actor, *, weekdays, period, subject=None, teacher=None):
    """Put one lesson in a period on one or more days, or clear it when subject is None.

    All or nothing: if the teacher is busy on any chosen day, nothing changes.
    """
    if period.is_break:
        raise WorkflowError(f"{period.name} is a break and cannot hold a subject.")
    if (subject is None) != (teacher is None):
        raise WorkflowError("Choose both a subject and a teacher.")
    item = _open_for_edit(section, actor)
    if subject is not None:
        clashes = validate_slot_batch(
            section.school,
            section,
            [
                {"weekday": day, "period": period, "subject": subject, "teacher": teacher}
                for day in weekdays
            ],
            exclude_item=item,
        )
        if clashes:
            raise WorkflowError(" ".join(clashes))
    before = {
        slot.weekday: slot
        for slot in item.timetable_slots.filter(
            period=period, weekday__in=weekdays
        ).select_related("subject", "teacher__user")
    }
    old = {weekday_label(day): _lesson_text(before.get(day)) for day in weekdays}
    item.timetable_slots.filter(period=period, weekday__in=weekdays).delete()
    new = {weekday_label(day): "Free" for day in weekdays}
    if subject is not None:
        for day in weekdays:
            slot = TimetableSlot.objects.create(
                school=section.school,
                work_item=item,
                section=section,
                weekday=day,
                period=period,
                subject=subject,
                teacher=teacher,
            )
            new[weekday_label(day)] = _lesson_text(slot)
    _record_edit(item, actor, old, new, f"{period.name} changed.")
    return item


@transaction.atomic
def copy_day(section, actor, *, from_day, to_days):
    """Replace whole days with another day's lessons. Returns messages for lessons left out.

    A lesson is left out when its teacher is already in another class at that time.
    """
    to_days = [day for day in to_days if day != from_day]
    if not to_days:
        raise WorkflowError("Choose at least one other day to copy to.")
    item = _open_for_edit(section, actor)
    source = list(
        item.timetable_slots.filter(weekday=from_day, period__archived_at__isnull=True)
        .select_related("period", "subject", "teacher__user")
        .order_by("period__number")
    )
    if not source:
        raise WorkflowError(f"{weekday_label(from_day)} has no lessons to copy.")
    old_count = item.timetable_slots.filter(weekday__in=to_days).count()
    item.timetable_slots.filter(weekday__in=to_days).delete()
    skipped = []
    copied = 0
    for day in to_days:
        for slot in source:
            clashes = find_clashes(
                section.school,
                section=section,
                weekday=day,
                period=slot.period,
                teacher=slot.teacher,
                exclude_item=item,
            )
            if clashes:
                skipped.extend(clashes)
                continue
            TimetableSlot.objects.create(
                school=section.school,
                work_item=item,
                section=section,
                weekday=day,
                period=slot.period,
                subject=slot.subject,
                teacher=slot.teacher,
            )
            copied += 1
    _record_edit(
        item,
        actor,
        {"slots": old_count},
        {"slots": copied},
        f"{weekday_label(from_day)} copied to {', '.join(weekday_label(d) for d in to_days)}.",
    )
    return skipped


def swap_choices(section, slot):
    """Lessons in other classes at the same time as `slot`, each a possible swap."""
    out = []
    for other in Section.objects.filter(
        school=section.school, archived_at__isnull=True
    ).exclude(pk=section.pk):
        item = editor_timetable(other)
        theirs = slots_by_key(item).get((slot.weekday, slot.period_id)) if item else None
        if theirs is not None and theirs.teacher_id != slot.teacher_id:
            out.append(theirs)
    return out


def _lesson_pair_days(mine, theirs, slot, their_slot):
    """Weekdays on which the same two lessons meet in this period."""

    def same(item, day, wanted):
        found = slots_by_key(item).get((day, wanted.period_id))
        return found is not None and (found.subject_id, found.teacher_id) == (
            wanted.subject_id,
            wanted.teacher_id,
        )

    return [d for d in range(7) if same(mine, d, slot) and same(theirs, d, their_slot)]


@transaction.atomic
def swap_lessons(section, actor, *, slot_id, other_slot_id, every_day=False):
    """Two classes exchange the lesson (subject and teacher) they have at the same time.

    A class that is already published gets the change straight away, and both classes change
    in one step, so neither teacher is ever in two places. Returns a summary.
    """
    from workflow.services import publish_timetables_together

    lock_school_timetables(section.school)
    slot, theirs = (
        TimetableSlot.objects.select_related("work_item", "section", "period")
        .filter(school=section.school, pk=pk)
        .first()
        for pk in (slot_id, other_slot_id)
    )
    changed = WorkflowError("One of these lessons has just changed. Open the lesson and try again.")
    if slot is None or theirs is None:
        raise changed
    other = theirs.section
    mine_item, their_item = editor_timetable(section), editor_timetable(other)
    if (
        slot.section_id != section.pk
        or other.pk == section.pk
        or other.archived_at is not None
        or mine_item is None
        or their_item is None
        or slot.work_item_id != mine_item.pk
        or theirs.work_item_id != their_item.pk
        or (slot.weekday, slot.period_id) != (theirs.weekday, theirs.period_id)
    ):
        raise changed
    published = [s for s in (section, other) if live_timetable(s) is not None]
    if published and actor.role != User.Role.ADMIN:
        raise WorkflowError("Only the school admin can swap lessons in a published timetable.")
    for each in published:
        waiting = open_timetable_for(each)
        if waiting is None:
            continue
        if waiting.state not in rules.OPEN_FOR_AUTHOR:
            raise WorkflowError(f"{each.label} has a change waiting for approval. Decide that first.")
        if count_changes(waiting, live_timetable(each)):
            raise WorkflowError(
                f"{each.label} has changes that are not published yet. Publish or undo them first, then swap."
            )
    days = _lesson_pair_days(mine_item, their_item, slot, theirs) if every_day else [slot.weekday]
    period = slot.period
    a, b = _open_for_edit(section, actor), _open_for_edit(other, actor)
    for day in days:
        x = a.timetable_slots.select_related("subject", "teacher__user").get(weekday=day, period=period)
        y = b.timetable_slots.select_related("subject", "teacher__user").get(weekday=day, period=period)
        old = (_lesson_text(x), _lesson_text(y))
        x.subject, x.teacher, y.subject, y.teacher = y.subject, y.teacher, x.subject, x.teacher
        x.save(update_fields=["subject", "teacher"])
        y.save(update_fields=["subject", "teacher"])
        when = f"{period.name}, {weekday_label(day)}"
        _record_edit(a, actor, {when: old[0]}, {when: old[1]}, f"Swapped with {other.label}.")
        _record_edit(b, actor, {when: old[1]}, {when: old[0]}, f"Swapped with {section.label}.")
    gone = [i.supersedes_id for i in (a, b) if i.supersedes_id]
    for item, where in ((a, section), (b, other)):
        clashes = []
        for changed_slot in item.timetable_slots.filter(weekday__in=days, period=period).select_related(
            "teacher__user"
        ):
            clashes += find_clashes(
                section.school,
                section=where,
                weekday=changed_slot.weekday,
                period=period,
                teacher=changed_slot.teacher,
                exclude_item=item,
                replaced=gone,
            )
        if clashes:
            raise WorkflowError(" ".join(clashes))
    to_publish = [item for item, where in ((a, section), (b, other)) if where in published]
    if to_publish:
        publish_timetables_together(to_publish, actor)
    return {"other": other, "days": days, "published": published}


@transaction.atomic
def undo_unpublished_changes(section, actor):
    """Put the draft back to what is published (or to empty when nothing is)."""
    if open_timetable_for(section) is None:
        raise WorkflowError("There are no unpublished changes to undo.")
    item = _open_for_edit(section, actor)
    old_count = item.timetable_slots.count()
    item.timetable_slots.all().delete()
    live = live_timetable(section)
    if live is not None:
        copy_timetable_slots(live, item)
    _record_edit(
        item, actor, {"slots": old_count}, {"slots": item.timetable_slots.count()}, "Changes undone."
    )
    return item


def busy_teachers(school, *, weekday, period, section):
    """{teacher_id: class label} for teachers already in another class at this time."""
    items = _relevant_items_for_clash(school).exclude(section=section)
    slots = TimetableSlot.objects.filter(
        school=school, work_item__in=items, weekday=weekday, period=period
    ).select_related("section")
    return {slot.teacher_id: slot.section.label for slot in slots}


def count_changes(item, live):
    """How many lessons differ between a draft and the published timetable."""

    def lessons(source):
        if source is None:
            return {}
        return {
            (s.weekday, s.period_id): (s.subject_id, s.teacher_id)
            for s in source.timetable_slots.all()
        }

    mine, theirs = lessons(item), lessons(live)
    return sum(1 for key in mine.keys() | theirs.keys() if mine.get(key) != theirs.get(key))


def timetable_status(section, live, open_item):
    """Plain-language status, used on the class list and on the timetable itself."""
    if open_item is not None and open_item.state in rules.OPEN_FOR_AUTHOR:
        if live is None:
            sent_back = open_item.state == WorkItem.State.RETURNED
            return {
                "code": "draft",
                "tone": "attention",
                "label": "Sent back" if sent_back else "Not published yet",
            }
        changes = count_changes(open_item, live)
        if changes:
            return {
                "code": "changes",
                "tone": "attention",
                "label": f"Published · {changes} change{'' if changes == 1 else 's'} not published yet",
            }
        return {"code": "live", "tone": "ready", "label": "Published"}
    if open_item is not None:
        label = "Waiting for approval"
        return {
            "code": "waiting",
            "tone": "attention",
            "label": "Published · change waiting for approval" if live else label,
        }
    if live is not None:
        return {"code": "live", "tone": "ready", "label": "Published"}
    return {"code": "none", "tone": "later", "label": "No timetable yet"}
