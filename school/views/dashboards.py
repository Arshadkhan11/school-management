from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render

from ..access import role_required
from ..forms import SettingsForm, StyleSampleForm
from ..attendance import child_mark, school_today, waiting_count
from ..models import Section, Student, Teacher, User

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
    "substitutions": {
        "title": "Substitutions",
        "text": "Substitute teachers for absent staff will be arranged here.",
        "roles": {User.Role.ADMIN, User.Role.TEACHER},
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
        return render(request, "school/dashboard_management.html")
    raise PermissionDenied


def _coordinator_dashboard(request):
    return render(request, "school/dashboard_coordinator.html")


def _admin_dashboard(request):
    school = request.user.school
    day = school_today()
    return render(
        request,
        "school/dashboard_admin.html",
        {
            "student_count": Student.objects.filter(school=school).count(),
            "teacher_count": Teacher.objects.filter(school=school).count(),
            "section_count": Section.objects.filter(school=school).count(),
            "pending_count": waiting_count(school, day),
        },
    )


def _teacher_dashboard(request):
    sections = Section.objects.filter(class_teacher__user=request.user)
    day = school_today()
    return render(
        request,
        "school/dashboard_teacher.html",
        {
            "section_count": sections.count(),
            "student_count": Student.objects.filter(section__in=sections).count(),
            "pending_count": waiting_count(
                request.user.school,
                day,
                teacher=Teacher.objects.filter(user=request.user).first(),
            ),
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
    if request.method == "POST":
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
    else:
        form = SettingsForm(initial=initial, include_school=include_school, user=request.user)
    return render(
        request,
        "school/settings.html",
        {"form": form, "include_school": include_school},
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


@role_required(User.Role.ADMIN)
def styleguide(request):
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


@role_required(User.Role.ADMIN)
def styleguide_form(request):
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
