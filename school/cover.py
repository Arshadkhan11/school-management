"""Substitute teachers: lessons whose teacher is on approved leave, and who covers them.

A booking counts only while the reason for it is still true. When leave is cancelled or the
timetable changes, `release_stale_cover` cancels the booking and tells the substitute.
"""

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from workflow.models import WorkItem
from workflow.services import WorkflowError

from .attendance import school_today
from .calendar import day_status, record_school_audit
from .models import (
    LeaveRequest,
    SchoolAuditEvent,
    Substitution,
    Teacher,
    TeacherSubject,
    TimetableSlot,
    User,
)


def teachers_away(school, day):
    return set(
        LeaveRequest.objects.filter(
            school=school,
            kind=LeaveRequest.Kind.TEACHER,
            status=LeaveRequest.Status.APPROVED,
            from_date__lte=day,
            to_date__gte=day,
        ).values_list("teacher_id", flat=True)
    )


def _live_slots(school, day):
    return (
        TimetableSlot.objects.filter(
            school=school,
            weekday=day.weekday(),
            work_item__kind=WorkItem.Kind.TIMETABLE,
            work_item__state=WorkItem.State.PUBLISHED,
            work_item__superseded_at__isnull=True,
            section__archived_at__isnull=True,
            period__archived_at__isnull=True,
        )
        .select_related("section", "period", "subject", "teacher__user")
        .order_by("period__number", "section__grade_sort", "section__name")
    )


def _bookings(school, **filters):
    return Substitution.objects.filter(
        school=school, cancelled_at__isnull=True, **filters
    ).select_related("substitute__user", "absent_teacher__user", "section", "period", "subject")


def booked_count(school):
    """Substitutes booked from today on. Compare before and after to see what a change released."""
    return _bookings(school, day__gte=school_today()).count()


def _still_true(booking, slots, away):
    """Is the lesson still there, its teacher still away, and the substitute still free?"""
    lesson = next(
        (
            s
            for s in slots
            if s.section_id == booking.section_id and s.period_id == booking.period_id
        ),
        None,
    )
    busy = any(
        s.period_id == booking.period_id and s.teacher_id == booking.substitute_id for s in slots
    )
    return (
        lesson is not None
        and lesson.teacher_id == booking.absent_teacher_id
        and booking.absent_teacher_id in away
        and booking.substitute_id not in away
        and booking.substitute.archived_at is None
        and not busy
    )


def cover_by_lesson(school, day):
    """{(section_id, period_id): booking} for bookings that still hold on this day."""
    bookings = list(_bookings(school, day=day))
    if not bookings:
        return {}
    slots, away = list(_live_slots(school, day)), teachers_away(school, day)
    return {
        (b.section_id, b.period_id): b for b in bookings if _still_true(b, slots, away)
    }


def lessons_needing_cover(school, day):
    """Published lessons on `day` whose teacher is away: who covers each, and who is free."""
    status = day_status(school, day)
    if not status["working"]:
        return {"no_school": True, "label": status["label"], "rows": [], "open": 0}
    away = teachers_away(school, day)
    if not away:
        return {"no_school": False, "label": "", "rows": [], "open": 0}
    slots = list(_live_slots(school, day))
    booked = cover_by_lesson(school, day)
    busy, load = {}, {}
    for slot in slots:
        busy.setdefault(slot.period_id, set()).add(slot.teacher_id)
        load[slot.teacher_id] = load.get(slot.teacher_id, 0) + 1
    for (_section, period_id), booking in booked.items():
        busy.setdefault(period_id, set()).add(booking.substitute_id)
        load[booking.substitute_id] = load.get(booking.substitute_id, 0) + 1
    staff = [
        teacher
        for teacher in Teacher.objects.filter(school=school, archived_at__isnull=True)
        .select_related("user")
        .order_by("user__full_name", "pk")
        if teacher.pk not in away
    ]
    links = set(
        TeacherSubject.objects.filter(school=school).values_list("teacher_id", "subject_id")
    )
    rows = []
    for slot in slots:
        if slot.teacher_id not in away:
            continue
        booking = booked.get((slot.section_id, slot.period_id))
        current = booking.substitute_id if booking else None
        free = [
            {"teacher": t, "lessons": load.get(t.pk, 0), "selected": t.pk == current}
            for t in staff
            if t.pk == current or t.pk not in busy[slot.period_id]
        ]
        # Fewest lessons that day first, so the extra work is shared out.
        free.sort(key=lambda row: row["lessons"])
        rows.append(
            {
                "slot": slot,
                "booking": booking,
                "same_subject": [r for r in free if (r["teacher"].pk, slot.subject_id) in links],
                "others": [r for r in free if (r["teacher"].pk, slot.subject_id) not in links],
            }
        )
    return {
        "no_school": False,
        "label": "",
        "rows": rows,
        "open": sum(1 for row in rows if row["booking"] is None),
    }


def upcoming_cover(teacher):
    """Lessons this teacher has been asked to take after today."""
    out = []
    days = (
        _bookings(teacher.school, substitute=teacher, day__gt=school_today())
        .order_by("day")
        .values_list("day", flat=True)
        .distinct()
    )
    for day in days:
        if not day_status(teacher.school, day)["working"]:
            continue
        mine = [b for b in cover_by_lesson(teacher.school, day).values() if b.substitute_id == teacher.pk]
        out.extend(sorted(mine, key=lambda b: b.period.number))
    return out


def _require_office(actor, school):
    from .access import can_use_workflow

    if (
        not can_use_workflow(actor)
        or actor.school_id != school.pk
        or actor.role not in (User.Role.ADMIN, User.Role.COORDINATOR)
    ):
        raise PermissionDenied


def _prepare(actor, school, day):
    from .timetable import lock_school_timetables
    from workflow.services import _require_full

    _require_office(actor, school)
    lock_school_timetables(school)
    _require_full(school)
    if day < school_today():
        raise WorkflowError("That day is over, so its substitutes cannot be changed.")


def _cancel(booking, actor, why):
    from .notify import notify_cover_cancelled, run_notify_hook

    booking.cancelled_at = timezone.now()
    booking.save(update_fields=["cancelled_at"])
    _audit(booking, actor, SchoolAuditEvent.Action.COVER_CANCEL, why)
    run_notify_hook("notify_cover_cancelled", lambda: notify_cover_cancelled(booking=booking))


def _audit(booking, actor, action, note):
    record_school_audit(
        booking.school,
        actor,
        action,
        note=note,
        new_value={
            "substitution_id": booking.pk,
            "day": booking.day.isoformat(),
            "class": booking.section.label,
            "period": booking.period.name,
            "absent_teacher_id": booking.absent_teacher_id,
            "substitute_id": booking.substitute_id,
        },
    )


@transaction.atomic
def assign_substitute(actor, school, *, day, section_id, period_id, teacher_id):
    """Book a free teacher for one lesson on one day, replacing any earlier choice."""
    from .notify import notify_cover_assigned, run_notify_hook

    _prepare(actor, school, day)
    release_stale_cover(school, actor)
    row = next(
        (
            r
            for r in lessons_needing_cover(school, day)["rows"]
            if r["slot"].section_id == section_id and r["slot"].period_id == period_id
        ),
        None,
    )
    if row is None:
        raise WorkflowError("This lesson no longer needs a substitute.")
    chosen = next(
        (r["teacher"] for r in row["same_subject"] + row["others"] if r["teacher"].pk == teacher_id),
        None,
    )
    if chosen is None:
        raise WorkflowError("That teacher is not free at this time. Choose another teacher.")
    if row["booking"] is not None:
        if row["booking"].substitute_id == chosen.pk:
            return row["booking"]
        _cancel(row["booking"], actor, "Another teacher was chosen.")
    slot = row["slot"]
    booking = Substitution.objects.create(
        school=school,
        day=day,
        section=slot.section,
        period=slot.period,
        subject=slot.subject,
        absent_teacher=slot.teacher,
        substitute=chosen,
        assigned_by=actor,
    )
    _audit(booking, actor, SchoolAuditEvent.Action.COVER_ASSIGN, "Substitute assigned.")
    run_notify_hook("notify_cover_assigned", lambda: notify_cover_assigned(booking=booking))
    return booking


@transaction.atomic
def remove_substitute(actor, school, *, day, section_id, period_id):
    _prepare(actor, school, day)
    booking = _bookings(school, day=day, section_id=section_id, period_id=period_id).first()
    if booking is None:
        raise WorkflowError("No substitute is booked for this lesson.")
    _cancel(booking, actor, "Removed by the office.")
    return booking


@transaction.atomic
def release_stale_cover(school, actor):
    """Cancel bookings from today on that no longer hold. Call after leave or timetable changes."""
    by_day = {}
    for booking in _bookings(school, day__gte=school_today()):
        by_day.setdefault(booking.day, []).append(booking)
    for day, bookings in by_day.items():
        slots, away = list(_live_slots(school, day)), teachers_away(school, day)
        for booking in bookings:
            if not _still_true(booking, slots, away):
                _cancel(booking, actor, "No longer needed: leave or timetable changed.")
