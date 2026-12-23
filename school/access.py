from functools import wraps

from django.conf import settings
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


def can_open_workflow_sandbox(user):
    """Sandbox is admin-only in DEBUG, or platform staff. Teachers and coordinators never."""
    if not user.is_authenticated:
        return False
    if user.is_platform_user:
        return True
    if user.role != User.Role.ADMIN or user.school_id is None:
        return False
    return bool(getattr(settings, "DEBUG", False))


def can_open_styleguide(user):
    """Styleguide: platform always, school admin only while DEBUG is on."""
    if not user.is_authenticated:
        return False
    if user.is_platform_user:
        return True
    if user.role != User.Role.ADMIN or user.school_id is None:
        return False
    return bool(getattr(settings, "DEBUG", False))


def can_create_sandbox_item(user):
    """Only a school admin creates test items, and only when the sandbox is visible."""
    return can_open_workflow_sandbox(user) and user.role == User.Role.ADMIN


def can_create_work_item(user, owner):
    if not can_use_workflow(user) or not _same_school(user, getattr(owner, "school_id", None)):
        return False
    if owner.role not in (User.Role.ADMIN, User.Role.TEACHER, User.Role.COORDINATOR):
        return False
    # Admin and coordinator open office items (including late attendance and marks). Teachers own their own.
    if user.role in (User.Role.ADMIN, User.Role.COORDINATOR):
        return True
    if user.role == User.Role.TEACHER:
        return owner.pk == user.pk
    return False


def _owns_work_item(user, item):
    return item.created_by_id == user.pk or item.submitted_by_id == user.pk


def _is_covered_class_teacher(user, item):
    """True when this user is the class teacher being covered on the register."""
    cover_for_id = getattr(item, "cover_for_id", None)
    if not cover_for_id:
        return False
    cover = getattr(item, "cover_for", None)
    if cover is None:
        return False
    return cover.user_id == user.pk


def can_submit_work_item(user, item):
    if not can_use_workflow(user) or not _same_school(user, item.school_id):
        return False
    # After cover is opened, the covered class teacher cannot submit or edit — correction only.
    if _is_covered_class_teacher(user, item):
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


def can_publish_timetable_directly(user, item):
    """The school admin decides the timetable. Coordinators still need an approver."""
    if not can_use_workflow(user) or not _same_school(user, item.school_id):
        return False
    return user.role == User.Role.ADMIN


def can_request_work_correction(user, item):
    if not can_use_workflow(user) or not _same_school(user, item.school_id):
        return False
    if user.role in (User.Role.ADMIN, User.Role.COORDINATOR):
        return True
    if user.role == User.Role.TEACHER:
        # Class teacher may correct even after a cover submit or office direct correction.
        if _is_covered_class_teacher(user, item):
            return True
        section = getattr(item, "section", None)
        if (
            section is not None
            and section.class_teacher_id
            and section.class_teacher.user_id == user.pk
        ):
            return True
        return _owns_work_item(user, item)
    return False


def eligible_approvers(item):
    """School admins and coordinators who may approve, excluding the requester."""
    submitter_id = item.submitted_by_id
    return (
        User.objects.filter(
            school_id=item.school_id,
            role__in=(User.Role.ADMIN, User.Role.COORDINATOR),
            is_active=True,
            archived_at__isnull=True,
        )
        .exclude(pk=submitter_id)
        .order_by("full_name", "pk")
    )


def can_mark_as_cover(user, section, day=None):
    """Admin or coordinator may cover when a class teacher is assigned."""
    from school.attendance import school_today

    day = day or school_today()
    if not user.is_authenticated or user.school_id != section.school_id:
        return False
    if user.role not in (User.Role.ADMIN, User.Role.COORDINATOR):
        return False
    if section.class_teacher_id is None:
        return False
    if getattr(section, "archived_at", None) is not None:
        return False
    if day > school_today():
        return False
    return True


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
