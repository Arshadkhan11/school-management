from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from django.db import transaction

from ..access import can_open_styleguide, role_required
from ..calendar import record_school_audit, school_settings
from ..forms import SchoolAttendanceSettingsForm, SettingsForm, StyleSampleForm
from ..cover import lessons_needing_cover
from ..insights import often_absent
from ..leave import can_decide_leave
from ..timetable import (
    live_timetable,
    open_timetable_for,
    pending_timetable_reviews,
    timetable_status,
    today_slots_for_section,
    today_slots_for_teacher,
)
from ..attendance import child_mark, pending_corrections, school_today, section_status, sections_for_day, submitted_after_cutoff, tally, waiting_count
from ..models import LeaveRequest, SchoolAuditEvent, SchoolSettings, Section, Student, Teacher, User
from workflow.models import WorkItem
from workflow import rules as workflow_rules

LATER = {
    "attendance": {
        "title": "Attendance",
        "text": "Teachers will mark today's attendance here.",
        "roles": {User.Role.ADMIN, User.Role.TEACHER, User.Role.PARENT},
    },
    "results": {
        "title": "Results",
        "text": "Exam marks will be entered and approved here.",
        "roles": {User.Role.ADMIN, User.Role.PARENT},
    },
    "timetable": {
        "title": "Timetable",
        "text": "The weekly class timetable will be shown here.",
        "roles": {User.Role.ADMIN, User.Role.TEACHER, User.Role.PARENT},
    },
    "reports": {
        "title": "Reports",
        "text": "Printable lists and summaries will be collected here.",
        "roles": {User.Role.ADMIN},
    },
}


@login_required
def home(request):
    user = request.user
    if user.school_id is None:
        raise PermissionDenied
    if user.role == User.Role.ADMIN:
        return _admin_dashboard(request)
    if user.role == User.Role.COORDINATOR:
        return _coordinator_dashboard(request)
    if user.role == User.Role.TEACHER:
        return _teacher_dashboard(request)
    if user.role == User.Role.PARENT:
        return _parent_dashboard(request)
    if user.role == User.Role.MANAGEMENT:
        return _management_dashboard(request)
    raise PermissionDenied


def _attendance_board(school, day):
    """Today's attendance status for every section, with how many still need attention."""
    sections = list(sections_for_day(school))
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
    for item in (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.ATTENDANCE,
            day=day,
            superseded_at__isnull=True,
            section__in=sections,
        )
        .exclude(state=WorkItem.State.PUBLISHED)
        .select_related("submitted_by", "created_by", "cover_for__user")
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
        if status["label"] == "Not started" and section.student_count:
            waiting += 1
        if status.get("missing_after_cutoff"):
            missing_after += 1
        cover_label = ""
        if item is not None and item.is_cover and item.submitted_at:
            cover_label = item.cover_label
        counts = tally(live or open_item)
        here = counts["present"] + counts["late"]
        rows.append(
            {
                "section": section,
                "status": status["label"],
                "tone": status["tone"],
                "counts": counts,
                "here": here,
                "marked": here + counts["absent"],
                "missing_after_cutoff": status.get("missing_after_cutoff", False),
                "submitted_after_cutoff": submitted_after_cutoff(item),
                "submitted_by": item.submitted_by if item and item.submitted_at else None,
                "submitted_at": item.submitted_at if item else None,
                "cover_label": cover_label,
                "url": reverse("attendance_section", args=[section.pk]),
            }
        )
    return {"rows": rows, "waiting": waiting, "missing_after": missing_after}


def _management_dashboard(request):
    """Read-only board of today's attendance status across sections."""
    day = school_today()
    return render(
        request,
        "school/dashboard_management.html",
        {"day": day, **_attendance_board(request.user.school, day)},
    )


def _coordinator_dashboard(request):
    return render(
        request,
        "school/dashboard_coordinator.html",
        {
            "attention": _needs_attention(request.user),
            "rows": _attendance_board(request.user.school, school_today())["rows"],
        },
    )


def _plural(count, one, many):
    return f"{count} {one if count == 1 else many}"


def _needs_attention(user):
    """What the office should look at today. Only things that need someone to act."""
    school = user.school
    day = school_today()
    rows = []

    def add(count, one, many, url_name, link):
        if count:
            rows.append({"text": _plural(count, one, many), "url": reverse(url_name), "link": link})

    add(
        waiting_count(school, day),
        "class has not sent attendance today",
        "classes have not sent attendance today",
        "attendance",
        "See attendance",
    )
    add(
        lessons_needing_cover(school, day)["open"],
        "lesson today needs another teacher",
        "lessons today need another teacher",
        "substitutions",
        "Choose a substitute",
    )
    add(
        sum(
            1
            for leave in LeaveRequest.objects.filter(
                school=school, status=LeaveRequest.Status.SUBMITTED
            ).select_related("student__section__class_teacher", "teacher")
            if leave.submitted_by_id != user.pk and can_decide_leave(user, leave)
        ),
        "leave request is waiting for a decision",
        "leave requests are waiting for a decision",
        "leave",
        "Open leave",
    )
    add(
        pending_corrections(school).count(),
        "attendance correction is waiting for approval",
        "attendance corrections are waiting for approval",
        "attendance_corrections",
        "Open corrections",
    )
    add(
        pending_timetable_reviews(school).count(),
        "timetable is waiting for approval",
        "timetables are waiting for approval",
        "timetable_review",
        "Open approvals",
    )
    unpublished = missing = 0
    for section in Section.objects.filter(school=school, archived_at__isnull=True):
        code = timetable_status(section, live_timetable(section), open_timetable_for(section))["code"]
        unpublished += code in ("draft", "changes")
        missing += code == "none"
    add(
        unpublished,
        "class timetable has changes that are not published",
        "class timetables have changes that are not published",
        "timetable",
        "Open timetable",
    )
    add(
        missing, "class has no timetable", "classes have no timetable", "timetable", "Open timetable"
    )
    add(
        len(often_absent(school)),
        "student is often absent",
        "students are often absent",
        "absences",
        "See students",
    )
    return rows


def _admin_dashboard(request):
    school = request.user.school
    day = school_today()
    return render(
        request,
        "school/dashboard_admin.html",
        {
            "student_count": Student.objects.filter(school=school, archived_at__isnull=True).count(),
            "teacher_count": Teacher.objects.filter(school=school, archived_at__isnull=True).count(),
            "section_count": Section.objects.filter(school=school, archived_at__isnull=True).count(),
            "pending_count": waiting_count(school, day),
            "attention": _needs_attention(request.user),
            "rows": _attendance_board(school, day)["rows"],
        },
    )


def _teacher_dashboard(request):
    sections = Section.objects.filter(class_teacher__user=request.user, archived_at__isnull=True)
    day = school_today()
    teacher = Teacher.objects.filter(user=request.user, archived_at__isnull=True).first()
    return render(
        request,
        "school/dashboard_teacher.html",
        {
            "section_count": sections.count(),
            "student_count": Student.objects.filter(
                section__in=sections, archived_at__isnull=True
            ).count(),
            "pending_count": waiting_count(
                request.user.school,
                day,
                teacher=teacher,
            ),
            "today_view": today_slots_for_teacher(teacher, day) if teacher else None,
            "now": timezone.localtime().time(),
            "absent_rows": often_absent(request.user.school, class_teacher=teacher) if teacher else [],
        },
    )


def _parent_dashboard(request):
    children = list(
        Student.objects.filter(parent_links__parent=request.user)
        .select_related("section__class_teacher__user")
        .order_by("full_name")
    )
    if not children:
        return render(request, "school/dashboard_parent.html", {"children": [], "child": None})
    requested = request.GET.get("child", "")
    if requested:
        child = next((item for item in children if str(item.pk) == requested), None)
        if child is None:
            raise PermissionDenied
    else:
        child = children[0]
    today = child_mark(child, school_today())
    return render(
        request,
        "school/dashboard_parent.html",
        {
            "children": children,
            "child": child,
            "attendance_word": today["word"],
            "attendance_tone": today["tone"],
            "today_view": today_slots_for_section(child.section, school_today()),
        },
    )


@login_required
def later_page(request, key):
    page = LATER.get(key)
    if page is None or request.user.role not in page["roles"] or request.user.school_id is None:
        raise PermissionDenied
    return render(request, "school/later.html", page)


@role_required(User.Role.ADMIN, User.Role.COORDINATOR, User.Role.TEACHER, User.Role.PARENT, User.Role.MANAGEMENT)
def settings_page(request):
    include_school = request.user.role == User.Role.ADMIN
    initial = {"full_name": request.user.full_name}
    if include_school:
        initial["school_name"] = request.user.school.name
    school = request.user.school
    settings_row = school_settings(school) if school else None
    attendance_form = None
    if include_school and settings_row:
        attendance_form = SchoolAttendanceSettingsForm(
            initial={
                "attendance_edit_cutoff": settings_row.attendance_edit_cutoff,
                "late_arrival_until": settings_row.late_arrival_until,
                "approval_mode": settings_row.approval_mode,
            }
        )
    if request.method == "POST":
        action = (request.POST.get("action") or "profile").strip()
        if action == "attendance_settings" and include_school:
            attendance_form = SchoolAttendanceSettingsForm(request.POST)
            if attendance_form.is_valid():
                with transaction.atomic():
                    old = {
                        "attendance_edit_cutoff": settings_row.attendance_edit_cutoff.strftime("%H:%M"),
                        "late_arrival_until": settings_row.late_arrival_until.strftime("%H:%M"),
                        "approval_mode": settings_row.approval_mode,
                    }
                    settings_row.attendance_edit_cutoff = attendance_form.cleaned_data["attendance_edit_cutoff"]
                    settings_row.late_arrival_until = attendance_form.cleaned_data["late_arrival_until"]
                    settings_row.approval_mode = attendance_form.cleaned_data["approval_mode"]
                    settings_row.save()
                    new = {
                        "attendance_edit_cutoff": settings_row.attendance_edit_cutoff.strftime("%H:%M"),
                        "late_arrival_until": settings_row.late_arrival_until.strftime("%H:%M"),
                        "approval_mode": settings_row.approval_mode,
                    }
                    record_school_audit(
                        school,
                        request.user,
                        SchoolAuditEvent.Action.SETTINGS_CHANGE,
                        note="Attendance settings changed.",
                        old_value=old,
                        new_value=new,
                    )
                messages.success(request, "Attendance settings saved.")
                return redirect("settings")
        else:
            form = SettingsForm(
                request.POST,
                include_school=include_school,
                user=request.user,
            )
            if form.is_valid():
                request.user.full_name = form.cleaned_data["full_name"]
                password = form.cleaned_data.get("password") or ""
                if password:
                    request.user.set_password(password)
                request.user.save()
                if password:
                    from django.contrib.auth import update_session_auth_hash

                    update_session_auth_hash(request, request.user)
                if include_school:
                    request.user.school.name = form.cleaned_data["school_name"]
                    request.user.school.save(update_fields=["name"])
                messages.success(request, "Settings saved.")
                return redirect("settings")
            return render(
                request,
                "school/settings.html",
                {
                    "form": form,
                    "include_school": include_school,
                    "attendance_form": attendance_form,
                    "approval_mode": settings_row.approval_mode if settings_row else "strict",
                    "approval_mode_label": (
                        settings_row.get_approval_mode_display() if settings_row else "Strict"
                    ),
                },
            )
    form = SettingsForm(initial=initial, include_school=include_school, user=request.user)
    return render(
        request,
        "school/settings.html",
        {
            "form": form,
            "include_school": include_school,
            "attendance_form": attendance_form,
            "approval_mode": settings_row.approval_mode if settings_row else "strict",
            "approval_mode_label": (
                settings_row.get_approval_mode_display() if settings_row else "Strict"
            ),
        },
    )


def _sample_rows():
    rows = []
    for number in range(1, 13):
        rows.append(
            {
                "pairs": [
                    {"label": "Admission number", "value": f"EX-{number:02d}"},
                    {"label": "Name", "value": f"Example pupil {number}"},
                    {"label": "Section", "value": "Class 6 A"},
                ]
            }
        )
    return rows


def _error_example():
    form = StyleSampleForm(data={"full_name": "", "section": ""}, auto_id="example_%s")
    form.is_valid()
    return form


def _help_example():
    return StyleSampleForm(auto_id="help_%s")


@login_required
def styleguide(request):
    if not can_open_styleguide(request.user):
        raise PermissionDenied
    form = StyleSampleForm()
    if request.method == "POST":
        form = StyleSampleForm(request.POST)
        saved = form.is_valid()
        if saved:
            form = StyleSampleForm()
        return render(
            request,
            "school/styleguide.html",
            {
                "form": form,
                "saved": saved,
                "error_form": _error_example(),
                "help_form": _help_example(),
                "sample_rows": _sample_rows(),
                "table_headers": ["Admission number", "Name", "Section"],
            },
        )
    return render(
        request,
        "school/styleguide.html",
        {
            "form": form,
            "saved": False,
            "error_form": _error_example(),
            "help_form": _help_example(),
            "sample_rows": _sample_rows(),
            "table_headers": ["Admission number", "Name", "Section"],
        },
    )


@login_required
def styleguide_form(request):
    if not can_open_styleguide(request.user):
        raise PermissionDenied
    if request.method != "POST":
        return redirect("styleguide")
    form = StyleSampleForm(request.POST)
    saved = form.is_valid()
    if saved:
        form = StyleSampleForm()
    context = {"form": form, "saved": saved}
    if request.headers.get("HX-Request"):
        return render(request, "school/_sample_form.html", context)
    return render(
        request,
        "school/styleguide.html",
        {
            **context,
            "error_form": _error_example(),
            "help_form": _help_example(),
            "sample_rows": _sample_rows(),
            "table_headers": ["Admission number", "Name", "Section"],
        },
    )
