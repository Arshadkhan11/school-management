"""One student's attendance, often absent, and substitutes for teachers on leave."""

from datetime import date, timedelta

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from workflow.services import WorkflowError

from ..access import role_required
from ..attendance import can_view_section, school_today
from ..cover import assign_substitute, lessons_needing_cover, remove_substitute
from ..insights import (
    ABSENCE_WINDOW_DAYS,
    month_back,
    often_absent,
    student_month,
    student_recent_months,
)
from ..models import Student, User

STAFF = (User.Role.ADMIN, User.Role.COORDINATOR, User.Role.MANAGEMENT, User.Role.TEACHER)


@role_required(*STAFF)
def student_attendance(request, pk):
    """Office staff see every student. A teacher sees students in the class they lead."""
    student = get_object_or_404(
        Student.objects.select_related("section__class_teacher__user"),
        pk=pk,
        school=request.user.school,
    )
    if not can_view_section(request.user, student.section):
        raise Http404
    this_month = school_today().replace(day=1)
    try:
        shown = date.fromisoformat(f"{request.GET.get('month') or this_month.isoformat()[:7]}-01")
    except ValueError as exc:
        raise Http404 from exc
    if shown > this_month or shown.year < 2000:
        raise Http404
    return render(
        request,
        "school/student_attendance.html",
        {
            "student": student,
            "month": student_month(student, shown.year, shown.month),
            "previous": month_back(shown, 1),
            "next": month_back(shown, -1) if shown < this_month else None,
            "recent": student_recent_months(student),
            "can_edit": request.user.role == User.Role.ADMIN,
        },
    )


@role_required(*STAFF)
def absences(request):
    teacher = None
    if request.user.role == User.Role.TEACHER:
        teacher = getattr(request.user, "teacher_profile", None)
        if teacher is None:
            raise PermissionDenied
    return render(
        request,
        "school/absences.html",
        {
            "rows": often_absent(request.user.school, class_teacher=teacher),
            "window": ABSENCE_WINDOW_DAYS,
        },
    )


@role_required(User.Role.ADMIN, User.Role.COORDINATOR, User.Role.TEACHER)
def substitutions(request):
    """Lessons whose teacher is on approved leave. The office books who takes each one."""
    today = school_today()
    school = request.user.school
    source = request.POST if request.method == "POST" else request.GET
    try:
        day = date.fromisoformat(source.get("day") or today.isoformat())
    except ValueError as exc:
        raise Http404 from exc
    if abs((day - today).days) > 366:
        raise Http404
    is_office = request.user.role != User.Role.TEACHER
    if request.method == "POST":
        if not is_office:
            raise PermissionDenied
        lesson = {
            "day": day,
            "section_id": _number(request.POST.get("section")),
            "period_id": _number(request.POST.get("period")),
        }
        try:
            if request.POST.get("action") == "remove":
                booking = remove_substitute(request.user, school, **lesson)
                messages.success(
                    request, f"{booking.substitute.user.full_name} was told they are no longer needed."
                )
            else:
                teacher_id = _number(request.POST.get("teacher"))
                if not teacher_id:
                    raise WorkflowError("Choose a teacher first.")
                booking = assign_substitute(request.user, school, teacher_id=teacher_id, **lesson)
                messages.success(
                    request,
                    f"{booking.substitute.user.full_name} will take {booking.section.label} in "
                    f"{booking.period.name}, and has been told.",
                )
        except WorkflowError as exc:
            messages.error(request, str(exc))
        return redirect(f"{reverse('substitutions')}?day={day.isoformat()}")
    return render(
        request,
        "school/substitutions.html",
        {
            "day": day,
            "is_today": day == today,
            "previous": day - timedelta(days=1),
            "next": day + timedelta(days=1),
            "cover": lessons_needing_cover(school, day),
            "can_assign": is_office and day >= today,
        },
    )


def _number(value):
    return int(value) if (value or "").isdigit() else 0
