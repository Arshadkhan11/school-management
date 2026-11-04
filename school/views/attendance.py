from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from ..access import role_required
from ..attendance import (
    can_mark,
    child_mark,
    mark_rows,
    posted_statuses,
    school_today,
    sections_for_day,
    sheet_for,
    tally,
)
from ..models import AttendanceMark, AttendanceSheet, Section, Student, User


def attendance_home(request):
    role = request.user.role
    if role == User.Role.ADMIN:
        return _admin_attendance(request)
    if role == User.Role.TEACHER:
        return _teacher_attendance(request)
    if role == User.Role.PARENT:
        return _parent_attendance(request)
    return _admin_attendance(request)


attendance_home = role_required(User.Role.ADMIN, User.Role.TEACHER, User.Role.PARENT)(attendance_home)


def attendance_section(request, pk):
    user = request.user
    if user.role == User.Role.PARENT:
        return HttpResponseNotAllowed(["GET"])
    section = get_object_or_404(
        Section.objects.select_related("class_teacher__user"),
        pk=pk,
        school=user.school,
    )
    if user.role == User.Role.TEACHER and (
        section.class_teacher is None or section.class_teacher.user_id != user.id
    ):
        raise Http404
    if request.method == "POST":
        if not can_mark(user, section):
            raise PermissionDenied
        return _save_sheet(request, section)
    return _show_sheet(request, section)


attendance_section = role_required(User.Role.ADMIN, User.Role.TEACHER)(attendance_section)


def _admin_attendance(request):
    day = school_today()
    sections = list(sections_for_day(request.user.school))
    sheets = {
        sheet.section_id: sheet
        for sheet in AttendanceSheet.objects.filter(day=day, section__in=sections).prefetch_related("marks")
    }
    rows = []
    waiting = 0
    for section in sections:
        sheet = sheets.get(section.pk)
        counts = tally(sheet)
        if section.student_count == 0:
            status = "No students"
            tone = "info"
        elif sheet is None:
            status = "Not yet"
            tone = "attention"
            waiting += 1
        else:
            status = "Sent"
            tone = "ready"
        rows.append(
            {
                "section": section,
                "status": status,
                "tone": tone,
                "counts": counts,
                "url": reverse("attendance_section", args=[section.pk]),
            }
        )
    return render(
        request,
        "school/attendance_admin.html",
        {"day": day, "rows": rows, "waiting": waiting},
    )


def _teacher_attendance(request):
    day = school_today()
    sections = list(
        sections_for_day(request.user.school).filter(class_teacher__user=request.user)
    )
    if len(sections) == 1:
        return _show_sheet(request, sections[0])
    sheets = set(
        AttendanceSheet.objects.filter(day=day, section__in=sections).values_list("section_id", flat=True)
    )
    rows = []
    for section in sections:
        rows.append(
            {
                "section": section,
                "sent": section.pk in sheets,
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
        return render(request, "school/attendance_parent.html", {"children": [], "child": None, "day": day})
    requested = request.GET.get("child", "")
    if requested:
        child = next((item for item in children if str(item.pk) == requested), None)
        if child is None:
            raise PermissionDenied
    else:
        child = children[0]
    today = child_mark(child, day)
    return render(
        request,
        "school/attendance_parent.html",
        {"children": children, "child": child, "day": day, "today": today},
    )


def _show_sheet(request, section, missing_ids=(), chosen=None):
    day = school_today()
    sheet = sheet_for(section, day)
    students = list(section.students.order_by("roll_number", "full_name"))
    return render(
        request,
        "school/attendance_sheet.html",
        {
            "section": section,
            "day": day,
            "sheet": sheet,
            "rows": mark_rows(section, sheet, missing_ids, chosen),
            "counts": tally(sheet),
            "can_mark": can_mark(request.user, section) and bool(students),
            "missing": bool(missing_ids),
        },
    )


def _save_sheet(request, section):
    students = list(section.students.order_by("roll_number", "full_name"))
    if not students:
        return _show_sheet(request, section)
    chosen, missing = posted_statuses(students, request.POST)
    if missing:
        return _show_sheet(request, section, missing, chosen)
    day = school_today()
    with transaction.atomic():
        sheet, _created = AttendanceSheet.objects.get_or_create(
            school=section.school,
            section=section,
            day=day,
            defaults={"submitted_at": timezone.now(), "submitted_by": request.user},
        )
        for student in students:
            AttendanceMark.objects.update_or_create(
                school=section.school,
                sheet=sheet,
                student=student,
                defaults={"status": chosen[student.pk]},
            )
        sheet.marks.exclude(student__in=students).delete()
        sheet.submitted_at = timezone.now()
        sheet.submitted_by = request.user
        sheet.save(update_fields=["submitted_at", "submitted_by"])
    messages.success(request, f"Attendance for {section.label} is saved.")
    return redirect("attendance_section", pk=section.pk)
