"""Single-user create for school admins (teacher, parent, coordinator)."""

from django.shortcuts import redirect, render
from django.urls import reverse

from ..access import role_required
from ..forms import SchoolUserCreateForm
from ..models import User
from ..people_services import PeopleError, create_login_user, suggest_username


@role_required(User.Role.ADMIN)
def user_create(request):
    school = request.user.school
    if request.method == "POST":
        form = SchoolUserCreateForm(request.POST, school=school)
        if form.is_valid():
            data = form.cleaned_data
            try:
                result = create_login_user(
                    actor=request.user,
                    school=school,
                    role=data["role"],
                    full_name=data["full_name"],
                    username=data["username"],
                    email=data.get("email") or "",
                    phone=data.get("phone") or "",
                    employee_code=data.get("employee_code") or "",
                    sections=list(data.get("sections") or []),
                    subjects=list(data.get("subjects") or []),
                    students=list(data.get("students") or []),
                )
            except PeopleError as exc:
                form.add_error(None, exc.messages[0] if getattr(exc, "messages", None) else str(exc))
            else:
                return render(
                    request,
                    "platform/revealed.html",
                    {
                        "title": "Login created",
                        "lede": f"Give this to {result['user'].full_name} once. It will not be shown again.",
                        "username": result["username"],
                        "password": result["password"],
                        "next_url": None,
                        "next_name": "school_users",
                    },
                )
    else:
        role = request.GET.get("role") or User.Role.TEACHER
        if role not in (User.Role.TEACHER, User.Role.PARENT, User.Role.COORDINATOR):
            role = User.Role.TEACHER
        form = SchoolUserCreateForm(
            school=school,
            initial={
                "role": role,
                "username": suggest_username(school, role, "New person"),
            },
        )
    return render(
        request,
        "school/form.html",
        {
            "title": "Add user",
            "lede": "A temporary password is generated and shown once. They must change it on first sign-in.",
            "form": form,
            "submit_label": "Create login",
        },
    )


@role_required(User.Role.ADMIN)
def username_suggest(request):
    """HTMX-friendly suggestion when the name or role changes."""
    school = request.user.school
    role = request.GET.get("role") or User.Role.TEACHER
    name = request.GET.get("full_name") or "user"
    if role not in (User.Role.TEACHER, User.Role.PARENT, User.Role.COORDINATOR):
        role = User.Role.TEACHER
    suggested = suggest_username(school, role, name)
    return render(
        request,
        "school/_username_suggest.html",
        {"username": suggested},
    )
