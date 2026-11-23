from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied

from .models import User


def role_required(*roles):
    def decorator(view):
        @login_required
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            user = request.user
            if user.role not in roles or user.school_id is None:
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return wrapper

    return decorator


def _same_school(user, school_id):
    return user.is_authenticated and user.school_id is not None and user.school_id == school_id


def can_use_workflow(user):
    """Parents have no workflow access in this phase."""
    return (
        user.is_authenticated
        and user.school_id is not None
        and user.role in (User.Role.ADMIN, User.Role.COORDINATOR, User.Role.TEACHER)
    )


def workflow_required(view):
    """School admin, coordinator, and teacher. Parents and anyone else are refused."""
    return role_required(User.Role.ADMIN, User.Role.COORDINATOR, User.Role.TEACHER)(view)


def can_create_sandbox_item(user):
    """Only a school admin creates test items. Other roles use the ones that exist."""
    return can_use_workflow(user) and user.role == User.Role.ADMIN


def can_create_work_item(user, owner):
    if not can_use_workflow(user) or not _same_school(user, getattr(owner, "school_id", None)):
        return False
    if owner.role not in (User.Role.ADMIN, User.Role.TEACHER):
        return False
    # Admin and coordinator open office items (including late attendance). Teachers own their own.
    if user.role in (User.Role.ADMIN, User.Role.COORDINATOR):
        return True
    if user.role == User.Role.TEACHER:
        return owner.pk == user.pk
    return False


def _owns_work_item(user, item):
    return item.created_by_id == user.pk or item.submitted_by_id == user.pk


def can_submit_work_item(user, item):
    if not can_use_workflow(user) or not _same_school(user, item.school_id):
        return False
    if user.role in (User.Role.ADMIN, User.Role.COORDINATOR):
        return True
    if user.role == User.Role.TEACHER:
        return _owns_work_item(user, item)
    return False


def can_edit_work_item(user, item):
    return can_submit_work_item(user, item)


def can_review_work_item(user, item):
    """Coordinators and admins review, approve, and publish. Maker-checker is a workflow rule."""
    if not can_use_workflow(user) or not _same_school(user, item.school_id):
        return False
    return user.role in (User.Role.ADMIN, User.Role.COORDINATOR)


def can_request_work_correction(user, item):
    return can_submit_work_item(user, item)


def can_record_payment(user):
    """Platform superuser, or support staff who were given this permission."""
    if not user.is_authenticated or not user.is_platform_user:
        return False
    if user.role == User.Role.PLATFORM_SUPERUSER:
        return True
    return bool(user.can_record_payment)


def can_manage_school_user(actor, target):
    """A school admin may reset or deactivate people in their own school, except other admins."""
    if not actor.is_authenticated or actor.role != User.Role.ADMIN or actor.school_id is None:
        return False
    if target.school_id != actor.school_id or target.is_platform_user:
        return False
    if target.role == User.Role.ADMIN:
        return False
    return target.role in User.SCHOOL_ROLES
