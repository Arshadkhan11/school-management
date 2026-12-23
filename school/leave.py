"""Leave requests for students (parent-filed) and teachers."""

from __future__ import annotations

from datetime import timedelta

from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from workflow.models import WorkItem
from workflow.services import WorkflowError, create_item, revise_attendance_for_leave, submit

from .attendance import live_version, school_today
from .calendar import is_working_day, record_school_audit, school_settings, working_days_in_range
from .models import (
    AttendanceMark,
    LEAVE_ONLY_REASON,
    LeaveRequest,
    ParentLink,
    School,
    SchoolAuditEvent,
    Section,
    Student,
    Teacher,
    User,
    is_leave_only_register,
)
from .people_services import require_writable_school

# Defaults (also listed in the Phase 7bc report).
LEAVE_SUBMIT_RATE_LIMIT = 20  # per user per hour
DEFAULT_LEAVE_PAST_DAYS_WINDOW = 7
# Stored in LeaveRequest.applied_days when the student had no prior mark (leave-only register).
UNMARKED_PREVIOUS = ""


class LeaveError(ValidationError):
    """Plain-language refusal for leave screens."""


def _check_submit_rate(school, actor):
    key = f"leave-submit:{school.pk}:{actor.pk}"
    count = cache.get(key, 0)
    if count >= LEAVE_SUBMIT_RATE_LIMIT:
        raise LeaveError("Too many leave requests in the last hour. Wait and try again.")
    cache.set(key, count + 1, timeout=3600)


def past_days_window(school):
    settings = school_settings(school)
    return getattr(settings, "leave_past_days_window", None) or DEFAULT_LEAVE_PAST_DAYS_WINDOW


def parent_children(user):
    return list(
        Student.objects.filter(
            school=user.school,
            archived_at__isnull=True,
            parent_links__parent=user,
        )
        .select_related("section")
        .order_by("full_name")
        .distinct()
    )


def class_teacher_sections(user):
    teacher = Teacher.objects.filter(school=user.school, user=user).first()
    if teacher is None:
        return Section.objects.none()
    return Section.objects.filter(
        school=user.school, class_teacher=teacher, archived_at__isnull=True
    )


def can_submit_student_leave(user, student):
    if user.role != User.Role.PARENT or user.school_id != student.school_id:
        return False
    return ParentLink.objects.filter(school=user.school, parent=user, student=student).exists()


def can_submit_teacher_leave(user):
    return (
        user.role == User.Role.TEACHER
        and Teacher.objects.filter(school=user.school, user=user, archived_at__isnull=True).exists()
    )


def can_decide_student_leave(user, leave):
    """Class teacher of the student's section, or coordinator/admin override."""
    if leave.kind != LeaveRequest.Kind.STUDENT or leave.student_id is None:
        return False
    if user.school_id != leave.school_id:
        return False
    if user.role in (User.Role.ADMIN, User.Role.COORDINATOR):
        return True
    if user.role != User.Role.TEACHER:
        return False
    section = leave.student.section
    if section is None or section.class_teacher_id is None:
        return False
    return section.class_teacher.user_id == user.pk


def can_decide_teacher_leave(user, leave):
    if leave.kind != LeaveRequest.Kind.TEACHER:
        return False
    if user.school_id != leave.school_id:
        return False
    return user.role in (User.Role.ADMIN, User.Role.COORDINATOR)


def can_decide_leave(user, leave):
    if leave.kind == LeaveRequest.Kind.STUDENT:
        return can_decide_student_leave(user, leave)
    return can_decide_teacher_leave(user, leave)


def _assert_not_self_approve(actor, leave):
    """Maker-checker: nobody decides their own leave (teacher-as-parent included)."""
    if leave.submitted_by_id == actor.pk:
        raise LeaveError("You cannot approve or reject a leave you submitted.")
    if leave.kind == LeaveRequest.Kind.TEACHER and leave.teacher_id:
        if leave.teacher.user_id == actor.pk:
            raise LeaveError("You cannot approve or reject your own leave.")
    if leave.kind == LeaveRequest.Kind.STUDENT and leave.student_id:
        # Teacher who is also a linked parent of this child cannot decide.
        if ParentLink.objects.filter(
            school=leave.school, parent=actor, student=leave.student
        ).exists():
            raise LeaveError("You cannot decide leave for your own child.")


def _validate_date_range(school, from_date, to_date):
    if from_date is None or to_date is None:
        raise LeaveError("Choose a from date and a to date.")
    if to_date < from_date:
        raise LeaveError("The to date must be on or after the from date.")
    today = school_today()
    window = past_days_window(school)
    earliest = today - timedelta(days=window)
    if from_date < earliest:
        raise LeaveError(
            f"Leave can only cover dates from the last {window} days onward."
        )
    working = working_days_in_range(school, from_date, to_date)
    if not working:
        raise LeaveError("Those dates have no working days on the school calendar.")
    return working


def _overlapping_exists(*, school, student=None, teacher=None, from_date, to_date, exclude_pk=None):
    qs = LeaveRequest.objects.filter(
        school=school,
        status__in=(LeaveRequest.Status.SUBMITTED, LeaveRequest.Status.APPROVED),
        from_date__lte=to_date,
        to_date__gte=from_date,
    )
    if student is not None:
        qs = qs.filter(student=student, kind=LeaveRequest.Kind.STUDENT)
    elif teacher is not None:
        qs = qs.filter(teacher=teacher, kind=LeaveRequest.Kind.TEACHER)
    else:
        return False
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return qs.exists()


def submit_student_leave(*, actor, student, from_date, to_date, reason):
    if not can_submit_student_leave(actor, student):
        raise PermissionDenied
    require_writable_school(actor.school)
    _check_submit_rate(actor.school, actor)
    reason = " ".join((reason or "").split())
    if not reason:
        raise LeaveError("Add a reason for the leave.")
    _validate_date_range(actor.school, from_date, to_date)
    if _overlapping_exists(
        school=actor.school, student=student, from_date=from_date, to_date=to_date
    ):
        raise LeaveError("This student already has leave covering those dates.")
    with transaction.atomic():
        leave = LeaveRequest.objects.create(
            school=actor.school,
            kind=LeaveRequest.Kind.STUDENT,
            status=LeaveRequest.Status.SUBMITTED,
            student=student,
            from_date=from_date,
            to_date=to_date,
            reason=reason,
            submitted_by=actor,
        )
        record_school_audit(
            actor.school,
            actor,
            SchoolAuditEvent.Action.LEAVE_SUBMIT,
            note=f"Leave {leave.pk}",
            new_value={
                "leave_id": leave.pk,
                "kind": leave.kind,
                "student_id": student.pk,
                "from_date": from_date.isoformat(),
                "to_date": to_date.isoformat(),
            },
        )
    return leave


def submit_teacher_leave(*, actor, from_date, to_date, reason):
    if not can_submit_teacher_leave(actor):
        raise PermissionDenied
    require_writable_school(actor.school)
    _check_submit_rate(actor.school, actor)
    teacher = Teacher.objects.get(school=actor.school, user=actor, archived_at__isnull=True)
    reason = " ".join((reason or "").split())
    if not reason:
        raise LeaveError("Add a reason for the leave.")
    _validate_date_range(actor.school, from_date, to_date)
    if _overlapping_exists(
        school=actor.school, teacher=teacher, from_date=from_date, to_date=to_date
    ):
        raise LeaveError("You already have leave covering those dates.")
    with transaction.atomic():
        leave = LeaveRequest.objects.create(
            school=actor.school,
            kind=LeaveRequest.Kind.TEACHER,
            status=LeaveRequest.Status.SUBMITTED,
            teacher=teacher,
            from_date=from_date,
            to_date=to_date,
            reason=reason,
            submitted_by=actor,
        )
        record_school_audit(
            actor.school,
            actor,
            SchoolAuditEvent.Action.LEAVE_SUBMIT,
            note=f"Leave {leave.pk}",
            new_value={
                "leave_id": leave.pk,
                "kind": leave.kind,
                "teacher_id": teacher.pk,
                "from_date": from_date.isoformat(),
                "to_date": to_date.isoformat(),
            },
        )
    return leave


def _leave_approved_reason(leave):
    """Workflow AuditEvent note / WorkItem.reason suffix for leave attendance."""
    return f"Leave {leave.pk} approved"


def _publish_leave_only_register(actor, section, day, student, leave):
    """Publish a leave-only register: On leave for this student, no marks for anyone else.

    Labelled ``Not taken (opened for leave only)``. Other students stay Not marked and
    are excluded from that day's attendance % denominator. Audit actor is the leave
    approver.
    """
    late_entry = day < school_today()
    if actor.role == User.Role.TEACHER:
        owner = actor
    elif section.class_teacher_id and section.class_teacher.user_id:
        owner = section.class_teacher.user
    else:
        owner = actor
    reason = f"{LEAVE_ONLY_REASON}. {_leave_approved_reason(leave)}"
    item = create_item(
        actor=actor,
        owner=owner,
        school=section.school,
        kind=WorkItem.Kind.ATTENDANCE,
        title=f"{section.label} · {day.isoformat()}",
        section=section,
        day=day,
        late_entry=late_entry,
    )
    item.reason = reason
    item.save(update_fields=["reason", "updated_at", "lock_version"])
    AttendanceMark.objects.create(
        school=section.school,
        work_item=item,
        student=student,
        status=AttendanceMark.Status.ON_LEAVE,
    )
    return submit(item, actor)


def _apply_student_attendance(actor, leave):
    """Set On leave via revision (or leave-only register) for each working day."""
    student = leave.student
    section = student.section
    if section is None:
        raise LeaveError("This student has no section.")
    reason = _leave_approved_reason(leave)
    applied = {}
    for day in working_days_in_range(leave.school, leave.from_date, leave.to_date):
        live = live_version(section, day)
        if live is None:
            # No register: leave-only live item — other students remain unmarked.
            applied[day.isoformat()] = UNMARKED_PREVIOUS
            _publish_leave_only_register(actor, section, day, student, leave)
            continue
        mark = AttendanceMark.objects.filter(work_item=live, student=student).first()
        previous = mark.status if mark else UNMARKED_PREVIOUS
        if previous == AttendanceMark.Status.ON_LEAVE:
            applied[day.isoformat()] = previous
            continue
        revise_attendance_for_leave(
            live,
            actor,
            student,
            AttendanceMark.Status.ON_LEAVE,
            reason,
        )
        applied[day.isoformat()] = previous
    return applied


def _reverse_student_attendance(actor, leave):
    student = leave.student
    section = student.section
    if section is None:
        return
    applied = leave.applied_days or {}
    for day_iso, previous in applied.items():
        from datetime import date as date_cls

        day = date_cls.fromisoformat(day_iso)
        if not is_working_day(leave.school, day):
            continue
        live = live_version(section, day)
        if live is None:
            continue
        mark = AttendanceMark.objects.filter(work_item=live, student=student).first()
        if mark is None or mark.status != AttendanceMark.Status.ON_LEAVE:
            continue
        if previous in AttendanceMark.Status.values:
            restore = previous
        else:
            # Was unmarked (leave-only register) — clear the mark again.
            restore = None
        revise_attendance_for_leave(
            live,
            actor,
            student,
            restore,
            f"Leave {leave.pk} reversed",
        )


def _lock_leave(leave):
    # select_for_update + outer joins (nullable FKs) is refused on Postgres.
    pk = leave.pk if hasattr(leave, "pk") else leave
    locked = LeaveRequest.objects.select_for_update().get(pk=pk)
    return LeaveRequest.objects.select_related(
        "student__section__class_teacher__user",
        "teacher__user",
        "submitted_by",
    ).get(pk=locked.pk)


def _release_cover(leave, actor):
    """A teacher's leave changed, so some substitutes may no longer be needed or available."""
    if leave.kind == LeaveRequest.Kind.TEACHER:
        from .cover import release_stale_cover

        release_stale_cover(leave.school, actor)


@transaction.atomic
def approve_leave(actor, leave, *, decision_reason="", override=False):
    from .notify import notify_leave_decided, run_notify_hook

    require_writable_school(leave.school if hasattr(leave, "school") else actor.school)
    leave = _lock_leave(leave)
    if leave.status != LeaveRequest.Status.SUBMITTED:
        raise LeaveError("Only a submitted leave can be approved.")
    if not can_decide_leave(actor, leave):
        raise PermissionDenied
    _assert_not_self_approve(actor, leave)
    if leave.kind == LeaveRequest.Kind.STUDENT:
        if _overlapping_exists(
            school=leave.school,
            student=leave.student,
            from_date=leave.from_date,
            to_date=leave.to_date,
            exclude_pk=leave.pk,
        ):
            raise LeaveError("This student already has leave covering those dates.")
    else:
        if _overlapping_exists(
            school=leave.school,
            teacher=leave.teacher,
            from_date=leave.from_date,
            to_date=leave.to_date,
            exclude_pk=leave.pk,
        ):
            raise LeaveError("This teacher already has leave covering those dates.")
    reason = " ".join((decision_reason or "").split())
    applied = {}
    if leave.kind == LeaveRequest.Kind.STUDENT:
        try:
            applied = _apply_student_attendance(actor, leave)
        except (WorkflowError, PermissionDenied) as exc:
            raise LeaveError(str(exc)) from exc
    leave.status = LeaveRequest.Status.APPROVED
    leave.decided_by = actor
    leave.decision_reason = reason
    leave.decided_at = timezone.now()
    leave.applied_days = applied
    leave.save()
    record_school_audit(
        leave.school,
        actor,
        SchoolAuditEvent.Action.LEAVE_APPROVE,
        note=f"Leave {leave.pk}",
        new_value={"leave_id": leave.pk, "override": bool(override)},
    )
    _release_cover(leave, actor)
    run_notify_hook("notify_leave_decided", lambda: notify_leave_decided(leave=leave))
    return leave


@transaction.atomic
def reject_leave(actor, leave, *, decision_reason):
    from .notify import notify_leave_decided, run_notify_hook

    require_writable_school(leave.school if hasattr(leave, "school") else actor.school)
    leave = _lock_leave(leave)
    if leave.status not in (LeaveRequest.Status.SUBMITTED, LeaveRequest.Status.APPROVED):
        raise LeaveError("Only a submitted or approved leave can be rejected.")
    if not can_decide_leave(actor, leave):
        raise PermissionDenied
    _assert_not_self_approve(actor, leave)
    reason = " ".join((decision_reason or "").split())
    if not reason:
        raise LeaveError("Say why you are rejecting this leave.")
    was_approved = leave.status == LeaveRequest.Status.APPROVED
    if was_approved and leave.kind == LeaveRequest.Kind.STUDENT:
        try:
            _reverse_student_attendance(actor, leave)
        except (WorkflowError, PermissionDenied) as exc:
            raise LeaveError(str(exc)) from exc
    leave.status = LeaveRequest.Status.REJECTED
    leave.decided_by = actor
    leave.decision_reason = reason
    leave.decided_at = timezone.now()
    leave.applied_days = {}
    leave.save()
    record_school_audit(
        leave.school,
        actor,
        SchoolAuditEvent.Action.LEAVE_REJECT,
        note=f"Leave {leave.pk}",
        new_value={"leave_id": leave.pk, "was_approved": was_approved},
    )
    _release_cover(leave, actor)
    run_notify_hook("notify_leave_decided", lambda: notify_leave_decided(leave=leave))
    return leave


@transaction.atomic
def cancel_leave(actor, leave):
    require_writable_school(leave.school if hasattr(leave, "school") else actor.school)
    leave = _lock_leave(leave)
    if leave.status != LeaveRequest.Status.SUBMITTED:
        raise LeaveError("Only a leave waiting for a decision can be cancelled.")
    allowed = False
    if leave.submitted_by_id == actor.pk:
        allowed = True
    if leave.kind == LeaveRequest.Kind.STUDENT and can_submit_student_leave(actor, leave.student):
        allowed = True
    if leave.kind == LeaveRequest.Kind.TEACHER and leave.teacher and leave.teacher.user_id == actor.pk:
        allowed = True
    if actor.role in (User.Role.ADMIN, User.Role.COORDINATOR) and actor.school_id == leave.school_id:
        allowed = True
    if not allowed:
        raise PermissionDenied
    leave.status = LeaveRequest.Status.CANCELLED
    leave.decided_by = actor
    leave.decided_at = timezone.now()
    leave.decision_reason = "Cancelled before decision."
    leave.save()
    record_school_audit(
        leave.school,
        actor,
        SchoolAuditEvent.Action.LEAVE_CANCEL,
        note=f"Leave {leave.pk}",
        new_value={"leave_id": leave.pk},
    )
    return leave


@transaction.atomic
def cancel_approved_leave(actor, leave, *, decision_reason=""):
    """Cancel after approval: reverse attendance the same way as reject-after-approve."""
    require_writable_school(leave.school if hasattr(leave, "school") else actor.school)
    leave = _lock_leave(leave)
    if leave.status != LeaveRequest.Status.APPROVED:
        raise LeaveError("Only an approved leave can be cancelled this way.")
    if not can_decide_leave(actor, leave):
        if actor.role not in (User.Role.ADMIN, User.Role.COORDINATOR):
            raise PermissionDenied
    if leave.kind == LeaveRequest.Kind.STUDENT:
        try:
            _reverse_student_attendance(actor, leave)
        except (WorkflowError, PermissionDenied) as exc:
            raise LeaveError(str(exc)) from exc
    reason = " ".join((decision_reason or "Cancelled after approval.").split())
    leave.status = LeaveRequest.Status.CANCELLED
    leave.decided_by = actor
    leave.decision_reason = reason
    leave.decided_at = timezone.now()
    leave.applied_days = {}
    leave.save()
    record_school_audit(
        leave.school,
        actor,
        SchoolAuditEvent.Action.LEAVE_CANCEL,
        note=f"Leave {leave.pk}",
        new_value={"leave_id": leave.pk, "after_approval": True},
    )
    _release_cover(leave, actor)
    return leave


def decide_leave(actor, leave, *, approve, decision_reason="", override=False):
    """Approve or reject. Concurrent callers: one wins; the other sees a non-submitted status."""
    if approve:
        return approve_leave(actor, leave, decision_reason=decision_reason, override=override)
    return reject_leave(actor, leave, decision_reason=decision_reason)


def leaves_for_parent(user):
    child_ids = ParentLink.objects.filter(parent=user, school=user.school).values_list(
        "student_id", flat=True
    )
    return (
        LeaveRequest.objects.filter(
            school=user.school, kind=LeaveRequest.Kind.STUDENT, student_id__in=child_ids
        )
        .select_related("student", "decided_by", "submitted_by")
        .order_by("-created_at", "-pk")
    )


def leave_queue_for_teacher(user):
    sections = class_teacher_sections(user)
    return (
        LeaveRequest.objects.filter(
            school=user.school,
            kind=LeaveRequest.Kind.STUDENT,
            status=LeaveRequest.Status.SUBMITTED,
            student__section__in=sections,
        )
        .select_related("student__section", "submitted_by")
        .order_by("from_date", "pk")
    )


def leaves_for_coordinator(school):
    return (
        LeaveRequest.objects.filter(school=school)
        .select_related("student__section", "teacher__user", "submitted_by", "decided_by")
        .order_by("-created_at", "-pk")
    )


def leaves_for_teacher_self(user):
    teacher = Teacher.objects.filter(school=user.school, user=user).first()
    if teacher is None:
        return LeaveRequest.objects.none()
    return (
        LeaveRequest.objects.filter(school=user.school, teacher=teacher)
        .select_related("decided_by")
        .order_by("-created_at", "-pk")
    )


def approved_leave_days_for_student(student, start, end):
    """Working days in [start, end] covered by an approved student leave."""
    leaves = LeaveRequest.objects.filter(
        school=student.school,
        kind=LeaveRequest.Kind.STUDENT,
        student=student,
        status=LeaveRequest.Status.APPROVED,
        from_date__lte=end,
        to_date__gte=start,
    )
    days = set()
    for leave in leaves:
        overlap_start = max(leave.from_date, start)
        overlap_end = min(leave.to_date, end)
        for day in working_days_in_range(student.school, overlap_start, overlap_end):
            days.add(day)
    return days
