"""Leave request screens for parents, teachers, class teachers, and coordinators."""

from datetime import date

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from ..access import role_required
from ..leave import (
    LeaveError,
    approve_leave,
    cancel_leave,
    can_decide_leave,
    can_submit_student_leave,
    can_submit_teacher_leave,
    leave_queue_for_teacher,
    leaves_for_coordinator,
    leaves_for_parent,
    leaves_for_teacher_self,
    parent_children,
    reject_leave,
    submit_student_leave,
    submit_teacher_leave,
)
from ..models import LeaveRequest, User
from ..people_services import PeopleError


def _parse_date(raw):
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


@role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.TEACHER,
    User.Role.PARENT,
)
def leave_home(request):
    user = request.user
    if user.role == User.Role.PARENT:
        return render(
            request,
            "school/leave_parent.html",
            {
                "leaves": leaves_for_parent(user),
                "children": parent_children(user),
            },
        )
    if user.role == User.Role.TEACHER:
        return render(
            request,
            "school/leave_teacher.html",
            {
                "queue": leave_queue_for_teacher(user),
                "mine": leaves_for_teacher_self(user),
            },
        )
    # Admin / coordinator
    return render(
        request,
        "school/leave_office.html",
        {"leaves": leaves_for_coordinator(user.school)},
    )


@role_required(User.Role.PARENT)
def leave_apply_student(request):
    children = parent_children(request.user)
    errors = []
    if request.method == "POST":
        student_id = request.POST.get("student")
        student = next((c for c in children if str(c.pk) == str(student_id)), None)
        from_date = _parse_date(request.POST.get("from_date"))
        to_date = _parse_date(request.POST.get("to_date"))
        reason = request.POST.get("reason", "")
        if student is None:
            errors.append("Choose one of your children.")
        else:
            try:
                submit_student_leave(
                    actor=request.user,
                    student=student,
                    from_date=from_date,
                    to_date=to_date,
                    reason=reason,
                )
                messages.success(request, "Leave request submitted.")
                return redirect("leave")
            except (LeaveError, PeopleError) as exc:
                errors = list(exc.messages) if hasattr(exc, "messages") else [str(exc)]
            except PermissionDenied:
                raise Http404 from None
    return render(
        request,
        "school/leave_apply_student.html",
        {"children": children, "errors": errors},
    )


@role_required(User.Role.TEACHER)
def leave_apply_teacher(request):
    if not can_submit_teacher_leave(request.user):
        raise Http404
    errors = []
    if request.method == "POST":
        from_date = _parse_date(request.POST.get("from_date"))
        to_date = _parse_date(request.POST.get("to_date"))
        reason = request.POST.get("reason", "")
        try:
            submit_teacher_leave(
                actor=request.user,
                from_date=from_date,
                to_date=to_date,
                reason=reason,
            )
            messages.success(request, "Leave request submitted.")
            return redirect("leave")
        except (LeaveError, PeopleError) as exc:
            errors = list(exc.messages) if hasattr(exc, "messages") else [str(exc)]
    return render(request, "school/leave_apply_teacher.html", {"errors": errors})


@role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.TEACHER,
    User.Role.PARENT,
)
def leave_detail(request, pk):
    leave = get_object_or_404(
        LeaveRequest.objects.select_related(
            "student__section", "teacher__user", "submitted_by", "decided_by"
        ),
        pk=pk,
        school=request.user.school,
    )
    user = request.user
    # Visibility
    visible = False
    if user.role in (User.Role.ADMIN, User.Role.COORDINATOR):
        visible = True
    elif user.role == User.Role.PARENT and leave.kind == LeaveRequest.Kind.STUDENT:
        visible = can_submit_student_leave(user, leave.student)
    elif user.role == User.Role.TEACHER:
        if leave.kind == LeaveRequest.Kind.TEACHER and leave.teacher and leave.teacher.user_id == user.pk:
            visible = True
        elif leave.kind == LeaveRequest.Kind.STUDENT and can_decide_leave(user, leave):
            visible = True
        elif leave.kind == LeaveRequest.Kind.STUDENT and leave.student_id:
            # Class teacher of section even after decision
            from ..leave import class_teacher_sections

            visible = leave.student.section_id in set(
                class_teacher_sections(user).values_list("pk", flat=True)
            )
    if not visible:
        raise Http404

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        reason = request.POST.get("decision_reason", "")
        try:
            if action == "approve":
                approve_leave(user, leave, decision_reason=reason, override=user.role == User.Role.COORDINATOR)
                messages.success(request, "Leave approved.")
            elif action == "reject":
                reject_leave(user, leave, decision_reason=reason)
                messages.success(request, "Leave rejected.")
            elif action == "cancel":
                cancel_leave(user, leave)
                messages.success(request, "Leave cancelled.")
            else:
                messages.error(request, "Unknown action.")
        except (LeaveError, PeopleError) as exc:
            messages.error(request, str(exc.messages[0] if hasattr(exc, "messages") else exc))
        except PermissionDenied:
            raise Http404 from None
        return redirect("leave_detail", pk=pk)

    return render(
        request,
        "school/leave_detail.html",
        {
            "leave": leave,
            "can_decide": can_decide_leave(user, leave)
            and leave.status == LeaveRequest.Status.SUBMITTED,
            "can_cancel": leave.status == LeaveRequest.Status.SUBMITTED
            and (
                leave.submitted_by_id == user.pk
                or (
                    leave.kind == LeaveRequest.Kind.STUDENT
                    and can_submit_student_leave(user, leave.student)
                )
            ),
        },
    )
