"""Password change, and the school admin page for access."""

from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from ..access import role_required
from ..forms import WidgetStyleMixin
from ..models import User
from ..people_services import PeopleError, reset_school_user_password, set_school_user_active


class OfficePasswordForm(WidgetStyleMixin, PasswordChangeForm):
    pass


@login_required
def password_change(request):
    form = OfficePasswordForm(user=request.user, data=request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        user.must_change_password = False
        user.save(update_fields=["must_change_password"])
        update_session_auth_hash(request, user)
        messages.success(request, "Password changed.")
        if user.is_platform_user:
            return redirect("platform_schools")
        return redirect("home")
    return render(
        request,
        "school/form.html",
        {
            "title": "Change your password",
            "lede": "Choose a new password before you continue.",
            "form": form,
            "submit_label": "Change password",
        },
    )


@role_required(User.Role.ADMIN)
def school_users(request):
    users = User.objects.filter(school=request.user.school).order_by("role", "username")
    return render(request, "school/users.html", {"users": users, "actor": request.user})


def _managed_user(request, pk):
    user = get_object_or_404(User, pk=pk, school=request.user.school)
    return user


@role_required(User.Role.ADMIN)
@require_POST
def school_user_reset(request, pk):
    target = _managed_user(request, pk)
    try:
        password = reset_school_user_password(
            actor=request.user,
            school=request.user.school,
            user=target,
        )
    except PermissionDenied:
        raise PermissionDenied
    except PeopleError as exc:
        messages.error(request, exc.messages[0] if getattr(exc, "messages", None) else str(exc))
        return redirect("school_users")
    return render(
        request,
        "platform/revealed.html",
        {
            "title": "Password reset",
            "lede": f"Give this to {target.full_name} once. It will not be shown again.",
            "username": target.username,
            "password": password,
            "next_url": None,
            "next_name": "school_users",
        },
    )


@role_required(User.Role.ADMIN)
@require_POST
def school_user_active(request, pk, active):
    target = _managed_user(request, pk)
    try:
        set_school_user_active(
            actor=request.user,
            school=request.user.school,
            user=target,
            active=active,
        )
    except PermissionDenied:
        raise PermissionDenied
    except PeopleError as exc:
        messages.error(request, exc.messages[0] if getattr(exc, "messages", None) else str(exc))
        return redirect("school_users")
    messages.success(request, f"{target.username} is {'active' if active else 'inactive'}.")
    return redirect("school_users")
