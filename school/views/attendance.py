"""Attendance screens. State changes go through workflow.services only."""

from datetime import date, datetime, timedelta

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from workflow.forms import CorrectionForm, ReturnForm
from workflow.models import WorkItem
from workflow.services import (
    WorkflowError,
    apply_direct_correction,
    approve,
    record_late_arrival,
    return_to_author,
)

from ..access import eligible_approvers, role_required
from ..attendance import (
    active_students,
    can_mark,
    can_open_late_entry,
    can_start_cover,
    can_view_section,
    child_history,
    child_mark,
    editor_mode,
    ensure_register,
    live_version,
    mark_diff,
    mark_rows,
    open_item_for,
    pending_corrections,
    posted_statuses,
    register_for_editor,
    revisions_for,
    save_and_maybe_submit,
    school_today,
    section_status,
    sections_for_day,
    start_correction,
    submitted_after_cutoff,
    tally,
)
from ..calendar import day_status, is_working_day
from ..forms import DirectCorrectionForm, LateArrivalForm
from ..timetable import today_slots_for_section
from ..models import AttendanceMark, Section, Student, User


def attendance_home(request):
    role = request.user.role
    if role == User.Role.TEACHER:
        return _teacher_attendance(request)
    if role == User.Role.PARENT:
        return _parent_attendance(request)
    if role == User.Role.MANAGEMENT:
        return _office_attendance(request, read_only=True)
    return _office_attendance(request)


attendance_home = role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.TEACHER,
    User.Role.PARENT,
    User.Role.MANAGEMENT,
)(attendance_home)


def attendance_section(request, pk, day=None):
    user = request.user
    if user.role == User.Role.PARENT:
        return HttpResponseNotAllowed(["GET"])
    section = get_object_or_404(
        Section.objects.select_related("class_teacher__user"),
        pk=pk,
        school=user.school,
    )
    if not can_view_section(user, section):
        raise Http404
    target_day = _parse_day(day) if day else school_today()
    if target_day > school_today():
        messages.error(request, "You cannot take attendance for a future day.")
        return redirect("attendance")
    if request.method == "POST":
        return _handle_section_post(request, section, target_day)
    return _show_register(request, section, target_day)


attendance_section = role_required(
    User.Role.ADMIN, User.Role.COORDINATOR, User.Role.TEACHER, User.Role.MANAGEMENT
)(attendance_section)


def attendance_corrections(request):
    school = request.user.school
    if request.method == "POST":
        item = get_object_or_404(
            WorkItem.objects.filter(
                school=school,
                kind=WorkItem.Kind.ATTENDANCE,
                supersedes__isnull=False,
                state=WorkItem.State.SUBMITTED,
            ),
            pk=request.POST.get("item"),
        )
        action = (request.POST.get("action") or "").strip()
        try:
            if action == "approve":
                approve(item, request.user)
                messages.success(request, "Correction approved and published.")
            elif action == "return":
                form = ReturnForm(request.POST)
                if not form.is_valid():
                    messages.error(request, "Say why you are returning this.")
                else:
                    return_to_author(item, request.user, form.cleaned_data["note"])
                    messages.success(request, "Returned to the author.")
            else:
                messages.error(request, "That action is not available.")
        except PermissionDenied:
            raise
        except WorkflowError as exc:
            messages.error(request, str(exc))
        return redirect("attendance_corrections")
    rows = []
    for item in pending_corrections(school):
        live = item.supersedes
        live_marks = {
            mark.student_id: mark.status for mark in (live.attendance_marks.all() if live else [])
        }
        new_marks = {mark.student_id: mark.status for mark in item.attendance_marks.all()}
        students = {
            mark.student_id: mark.student
            for mark in item.attendance_marks.select_related("student")
        }
        old_payload = [
            {
                "student_id": sid,
                "name": students[sid].full_name if sid in students else str(sid),
                "status": status,
            }
            for sid, status in live_marks.items()
        ]
        new_payload = [
            {
                "student_id": sid,
                "name": students[sid].full_name if sid in students else str(sid),
                "status": status,
            }
            for sid, status in new_marks.items()
        ]
        approvers = list(eligible_approvers(item))
        is_own = item.submitted_by_id == request.user.pk
        rows.append(
            {
                "item": item,
                "reason": item.reason,
                "who": item.submitted_by or item.created_by,
                "when": item.submitted_at,
                "changes": mark_diff(old_payload, new_payload),
                "url": reverse("attendance_register", args=[item.pk]),
                "approvers": approvers,
                "can_approve": (not is_own)
                and any(person.pk == request.user.pk for person in approvers),
                "is_own_request": is_own,
                "no_eligible_approver": not approvers,
            }
        )
    from workflow import rules as workflow_rules

    mode = workflow_rules.approval_mode_for(school)
    return render(
        request,
        "school/attendance_corrections.html",
        {
            "rows": rows,
            "return_form": ReturnForm(),
            "approval_mode": mode,
            "approval_mode_label": "Relaxed" if mode == "relaxed" else "Strict",
        },
    )


attendance_corrections = role_required(User.Role.ADMIN, User.Role.COORDINATOR)(attendance_corrections)


def attendance_register(request, pk):
    """Register detail: marks, revision history, audit trail, approve/return."""
    item = get_object_or_404(
        WorkItem.objects.select_related(
            "section",
            "created_by",
            "submitted_by",
            "approved_by",
            "published_by",
            "supersedes",
        ).prefetch_related("attendance_marks__student"),
        pk=pk,
        school=request.user.school,
        kind=WorkItem.Kind.ATTENDANCE,
    )
    if not can_view_section(request.user, item.section):
        raise Http404
    mode = editor_mode(request.user, item)
    if request.method == "POST":
        return _handle_register_post(request, item, mode)
    events = item.events.select_related("actor")
    history = revisions_for(item.section, item.day) if item.day else []
    live = live_version(item.section, item.day) if item.day else None
    return render(
        request,
        "school/attendance_register.html",
        {
            "item": item,
            "section": item.section,
            "day": item.day,
            "rows": mark_rows(item.section, item),
            "counts": tally(item),
            "mode": mode,
            "events": events,
            "history": history,
            "live": live,
            "submitted_after_cutoff": submitted_after_cutoff(item),
            "return_form": ReturnForm(),
            "correction_form": CorrectionForm(),
        },
    )


attendance_register = role_required(User.Role.ADMIN, User.Role.COORDINATOR, User.Role.TEACHER)(
    attendance_register
)


def _office_attendance(request, read_only=False):
    day = school_today()
    sections = list(sections_for_day(request.user.school))
    live_map = {
        item.section_id: item
        for item in WorkItem.objects.filter(
            kind=WorkItem.Kind.ATTENDANCE,
            day=day,
            state=WorkItem.State.PUBLISHED,
            superseded_at__isnull=True,
            section__in=sections,
        ).select_related("submitted_by", "cover_for__user")
    }
    open_map = {}
    for item in WorkItem.objects.filter(
        kind=WorkItem.Kind.ATTENDANCE,
        day=day,
        superseded_at__isnull=True,
        section__in=sections,
    ).exclude(state=WorkItem.State.PUBLISHED).select_related(
        "submitted_by", "created_by", "cover_for__user"
    ):
        open_map[item.section_id] = item
    rows = []
    waiting = 0
    missing_after = 0
    for section in sections:
        live = live_map.get(section.pk)
        open_item = open_map.get(section.pk)
        status = section_status(section, day, live, open_item)
        item = status.get("item")
        counts = tally(live or open_item)
        if status["label"] == "Not started" and section.student_count:
            waiting += 1
        if status.get("missing_after_cutoff"):
            missing_after += 1
        cover_label = ""
        if item is not None and item.is_cover and item.submitted_at:
            cover_label = item.cover_label
        rows.append(
            {
                "section": section,
                "status": status["label"],
                "tone": status["tone"],
                "counts": counts,
                "missing_after_cutoff": status.get("missing_after_cutoff", False),
                "submitted_after_cutoff": submitted_after_cutoff(item),
                "submitted_by": item.submitted_by if item and item.submitted_at else None,
                "submitted_at": item.submitted_at if item else None,
                "cover_label": cover_label,
                "url": reverse("attendance_section", args=[section.pk]),
            }
        )
    return render(
        request,
        "school/attendance_admin.html",
        {
            "day": day,
            "rows": rows,
            "waiting": waiting,
            "missing_after": missing_after,
            "corrections_url": reverse("attendance_corrections"),
            "pending_corrections": (
                0 if read_only else pending_corrections(request.user.school).count()
            ),
            "management_view": read_only,
        },
    )


def _teacher_attendance(request):
    day = school_today()
    sections = list(
        sections_for_day(request.user.school).filter(class_teacher__user=request.user)
    )
    if len(sections) == 1:
        # The register's forms post back to this same address, so they must be handled here too.
        if request.method == "POST":
            return _handle_section_post(request, sections[0], day)
        return _show_register(request, sections[0], day)
    rows = []
    for section in sections:
        live = live_version(section, day)
        open_item = open_item_for(section, day)
        status = section_status(section, day, live, open_item)
        rows.append(
            {
                "section": section,
                "status": status["label"],
                "tone": status["tone"],
                "url": reverse("attendance_section", args=[section.pk]),
            }
        )
    return render(
        request,
        "school/attendance_teacher.html",
        {"day": day, "rows": rows},
    )


def _parent_attendance(request):
    day = school_today()
    children = list(
        Student.objects.filter(parent_links__parent=request.user)
        .select_related("section")
        .order_by("full_name")
    )
    if not children:
        return render(
            request,
            "school/attendance_parent.html",
            {"children": [], "child": None, "day": day},
        )
    requested = request.GET.get("child", "")
    if requested:
        child = next((item for item in children if str(item.pk) == requested), None)
        if child is None:
            raise PermissionDenied
    else:
        child = children[0]
    today = child_mark(child, day)
    history = child_history(child, days=30)
    return render(
        request,
        "school/attendance_parent.html",
        {
            "children": children,
            "child": child,
            "day": day,
            "today": today,
            "history": history,
        },
    )


def _show_register(request, section, day, missing_ids=(), chosen=None, form_error=""):
    read_only = request.user.role == User.Role.MANAGEMENT
    status = day_status(section.school, day)
    item = register_for_editor(section, day)
    live = live_version(section, day)
    students = list(active_students(section))
    # Today: opening the page creates the draft for someone who may mark it.
    # Past days: only an explicit late-entry action creates a register.
    view_only_reason = ""
    if (
        not read_only
        and item is None
        and day == school_today()
        and status["working"]
        and can_mark(request.user, section, day)
        and students
    ):
        try:
            item = ensure_register(request.user, section, day)
        except (WorkflowError, PermissionDenied) as exc:
            # Show the class without marking. A redirect would come straight back here for a
            # teacher with one class, for ever.
            view_only_reason = (
                str(exc) if isinstance(exc, WorkflowError) else "You do not have access to do that. Ask the school office."
            )
    display = item or live
    from ..models import LEAVE_ONLY_REASON, is_leave_only_register

    leave_only_label = LEAVE_ONLY_REASON if is_leave_only_register(display) else ""
    mode = editor_mode(request.user, display)
    if read_only:
        mode = {
            **mode,
            "can_edit": False,
            "can_submit": False,
            "can_correct": False,
            "can_late_arrival": False,
            "can_direct_correct": False,
            "read_only": True,
        }
    can_edit = bool(students) and mode["can_edit"] and not read_only
    cover_item = display
    absent_choices = [
        (str(row["student"].pk), row["student"].full_name)
        for row in mark_rows(section, display)
        if row["status"] == AttendanceMark.Status.ABSENT
    ]
    late_form = LateArrivalForm(choices=absent_choices) if mode.get("can_late_arrival") else None
    # Recent working days for late-entry navigation (past 14 calendar days).
    recent_working = []
    if request.user.role in (User.Role.ADMIN, User.Role.COORDINATOR):
        today = school_today()
        for offset in range(1, 15):
            past = today - timedelta(days=offset)
            if is_working_day(section.school, past):
                recent_working.append(past)
    return render(
        request,
        "school/attendance_sheet.html",
        {
            "section": section,
            "day": day,
            "item": item,
            "live": live,
            "rows": mark_rows(section, display, missing_ids, chosen),
            "counts": tally(display),
            "can_mark": can_edit,
            "mode": mode,
            "missing": bool(missing_ids),
            "form_error": form_error,
            "is_today": day == school_today(),
            "late_entry": bool(item and item.late_entry),
            "can_open_late": (not read_only) and can_open_late_entry(request.user, section, day),
            "can_mark_cover": (not read_only)
            and status["working"]
            and can_start_cover(request.user, section, day),
            "cover_label": cover_item.cover_label if cover_item and cover_item.is_cover else "",
            "leave_only_label": leave_only_label,
            "correction_form": CorrectionForm(),
            "late_arrival_form": late_form,
            "direct_correction_form": DirectCorrectionForm(),
            "day_status": status,
            "recent_working_days": recent_working,
            "management_view": read_only,
            "view_only_reason": view_only_reason,
            "detail_url": reverse("attendance_register", args=[item.pk]) if item else (
                reverse("attendance_register", args=[live.pk]) if live else ""
            ),
            # Read-only context only — does not change attendance rules.
            "timetable_today": today_slots_for_section(section, day),
        },
    )


def _section_redirect(section, day):
    if day == school_today():
        return redirect("attendance_section", pk=section.pk)
    return redirect("attendance_section_day", pk=section.pk, day=day.isoformat())


def _handle_section_post(request, section, day):
    if request.user.role == User.Role.MANAGEMENT:
        raise PermissionDenied
    action = (request.POST.get("action") or "submit").strip()
    if action == "open_late":
        if not can_open_late_entry(request.user, section, day):
            raise PermissionDenied
        try:
            ensure_register(request.user, section, day)
        except WorkflowError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "Late-entry register opened.")
        return _section_redirect(section, day)

    if action == "mark_cover":
        if not can_start_cover(request.user, section, day):
            raise PermissionDenied
        reason = (request.POST.get("cover_reason") or "").strip()
        if not reason:
            return _show_register(
                request,
                section,
                day,
                form_error="Say why you are marking this as cover.",
            )
        try:
            ensure_register(request.user, section, day, cover_reason=reason)
        except PermissionDenied:
            raise
        except WorkflowError as exc:
            messages.error(request, str(exc))
            return _section_redirect(section, day)
        messages.success(
            request,
            f"Cover register opened for {section.class_teacher.user.full_name}.",
        )
        return _section_redirect(section, day)

    if action == "correct":
        item = live_version(section, day)
        if item is None:
            raise Http404
        form = CorrectionForm(request.POST)
        if not form.is_valid():
            return _show_register(request, section, day, form_error="A correction needs a reason.")
        try:
            start_correction(request.user, item, form.cleaned_data["reason"])
        except PermissionDenied:
            raise
        except WorkflowError as exc:
            messages.error(request, str(exc))
            return _section_redirect(section, day)
        messages.success(
            request,
            "Correction started. The original stays live until this one is approved.",
        )
        return _section_redirect(section, day)

    if action == "late_arrival":
        item = live_version(section, day)
        if item is None:
            raise Http404
        absent_choices = [
            (str(row["student"].pk), row["student"].full_name)
            for row in mark_rows(section, item)
            if row["status"] == AttendanceMark.Status.ABSENT
        ]
        form = LateArrivalForm(request.POST, choices=absent_choices)
        if not form.is_valid():
            return _show_register(
                request,
                section,
                day,
                form_error="Choose the student who arrived late.",
            )
        try:
            student = Student.objects.get(
                pk=form.cleaned_data["student"],
                school=request.user.school,
                section=section,
            )
            record_late_arrival(item, request.user, student, form.cleaned_data.get("note") or "")
        except PermissionDenied:
            raise
        except (Student.DoesNotExist, WorkflowError) as exc:
            messages.error(
                request,
                str(exc) if isinstance(exc, WorkflowError) else "Choose a student from this class.",
            )
            return _section_redirect(section, day)
        messages.success(request, "Late arrival recorded.")
        return _section_redirect(section, day)

    if action == "direct_correct":
        item = live_version(section, day)
        if item is None:
            raise Http404
        form = DirectCorrectionForm(request.POST)
        students = list(active_students(section))
        chosen, missing = posted_statuses(students, request.POST)
        if not form.is_valid() or missing:
            return _show_register(
                request,
                section,
                day,
                missing_ids=missing,
                chosen=chosen,
                form_error="A direct correction needs a reason and a status for every student.",
            )
        try:
            apply_direct_correction(item, request.user, chosen, form.cleaned_data["reason"])
        except PermissionDenied:
            raise
        except WorkflowError as exc:
            messages.error(request, str(exc))
            return _section_redirect(section, day)
        messages.success(request, "Direct correction published. No second approver.")
        return _section_redirect(section, day)

    item = register_for_editor(section, day)
    if item is None:
        try:
            item = ensure_register(request.user, section, day)
        except PermissionDenied:
            raise
        except WorkflowError as exc:
            messages.error(request, str(exc))
            return redirect("attendance")

    mode = editor_mode(request.user, item)
    if action in ("draft", "submit", "save") and not mode["can_edit"]:
        raise PermissionDenied

    students = list(active_students(section))
    if not students:
        return _show_register(request, section, day)

    chosen, missing = posted_statuses(students, request.POST)
    if missing and action in ("draft", "submit", "save"):
        return _show_register(request, section, day, missing, chosen)

    do_submit = action == "submit"
    try:
        item = save_and_maybe_submit(request.user, item, chosen, do_submit=do_submit)
    except PermissionDenied:
        raise
    except WorkflowError as exc:
        messages.error(request, str(exc))
        return _show_register(request, section, day, chosen=chosen, form_error=str(exc))

    if do_submit and item.state == WorkItem.State.PUBLISHED:
        messages.success(request, f"Attendance for {section.label} is saved.")
    elif do_submit:
        messages.success(request, "Correction submitted for approval.")
    else:
        messages.success(request, f"Draft saved for {section.label}.")
    return _section_redirect(section, day)


def _handle_register_post(request, item, mode):
    action = (request.POST.get("action") or "").strip()
    try:
        if action == "approve":
            if not mode["can_approve"]:
                raise PermissionDenied
            approve(item, request.user)
            messages.success(request, "Correction approved and published.")
        elif action == "return":
            if not mode["can_return"]:
                raise PermissionDenied
            form = ReturnForm(request.POST)
            if not form.is_valid():
                messages.error(request, "Say why you are returning this.")
                return redirect("attendance_register", pk=item.pk)
            return_to_author(item, request.user, form.cleaned_data["note"])
            messages.success(request, "Returned to the author.")
        elif action == "correct":
            form = CorrectionForm(request.POST)
            if not form.is_valid():
                messages.error(request, "A correction needs a reason.")
                return redirect("attendance_register", pk=item.pk)
            correction = start_correction(request.user, item, form.cleaned_data["reason"])
            messages.success(request, "Correction started.")
            return redirect("attendance_register", pk=correction.pk)
        else:
            raise WorkflowError("That action is not available.")
    except PermissionDenied:
        raise
    except WorkflowError as exc:
        messages.error(request, str(exc))
    return redirect("attendance_register", pk=item.pk)


def _parse_day(value):
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise Http404 from exc
