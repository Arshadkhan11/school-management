"""Monthly attendance report screen and CSV export."""

from calendar import month_name
from datetime import date

from django.contrib import messages
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render

from ..access import role_required
from ..attendance import can_view_section, school_today
from ..attendance_report import audit_report_export, build_monthly_report, report_csv
from ..models import Section, User


def _parse_year_month(request):
    today = school_today()
    try:
        year = int(request.GET.get("year") or today.year)
        month = int(request.GET.get("month") or today.month)
    except (TypeError, ValueError) as exc:
        raise Http404 from exc
    if year < 2000 or year > 2100 or month < 1 or month > 12:
        raise Http404
    return year, month


def _section_for_report(user, pk):
    section = get_object_or_404(
        Section.objects.select_related("class_teacher__user"),
        pk=pk,
        school=user.school,
    )
    if not can_view_section(user, section):
        raise Http404
    if user.role == User.Role.TEACHER:
        if section.class_teacher_id is None or section.class_teacher.user_id != user.pk:
            raise Http404
    if user.role == User.Role.PARENT:
        raise Http404
    return section


@role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.MANAGEMENT,
    User.Role.TEACHER,
)
def attendance_report_picker(request):
    user = request.user
    sections = Section.objects.filter(school=user.school, archived_at__isnull=True).order_by(
        "grade_sort", "name"
    )
    if user.role == User.Role.TEACHER:
        sections = sections.filter(class_teacher__user=user)
    today = school_today()
    return render(
        request,
        "school/attendance_report_picker.html",
        {
            "sections": sections,
            "year": today.year,
            "month": today.month,
            "months": [(i, month_name[i]) for i in range(1, 13)],
        },
    )


@role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.MANAGEMENT,
    User.Role.TEACHER,
)
def attendance_report(request, pk):
    section = _section_for_report(request.user, pk)
    year, month = _parse_year_month(request)
    report = build_monthly_report(section, year, month)
    return render(
        request,
        "school/attendance_report.html",
        {
            "report": report,
            "month_label": f"{month_name[month]} {year}",
            "csv_url": f"{request.path}?year={year}&month={month}&format=csv",
            "print_friendly": True,
        },
    )


@role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.MANAGEMENT,
    User.Role.TEACHER,
)
def attendance_report_csv(request, pk):
    section = _section_for_report(request.user, pk)
    year, month = _parse_year_month(request)
    report = build_monthly_report(section, year, month)
    audit_report_export(request.user.school, request.user, section, year, month)
    content = report_csv(report)
    filename = f"attendance-{section.label.replace(' ', '-')}-{year}-{month:02d}.csv"
    response = HttpResponse(content, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
