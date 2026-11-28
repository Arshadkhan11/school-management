"""Liveness probe and authenticated ops metrics."""

from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.http import HttpResponse, JsonResponse

from school.models import User
from school.notify import queue_depth


def health(request):
    """Public liveness: 200 with empty body when the process and DB respond.

    No queue depths, versions, or other details — load balancers and the public
    internet only need up/down. Ops metrics live on ``/internal/metrics/``.
    """
    try:
        connection.ensure_connection()
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:  # noqa: BLE001 — probe must not leak internals
        return HttpResponse(status=503)
    return HttpResponse(status=200)


def metrics_view(request):
    """Authenticated ops metrics.

    Platform staff see global queue depth. School admin/coordinator see only
    their own school's pending/failed counts (hook_failures stay global ops).
    """
    user = request.user
    if not user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if getattr(user, "is_platform_user", False):
        depth = queue_depth()
        scope = "global"
    elif user.school_id and user.role in (User.Role.ADMIN, User.Role.COORDINATOR):
        depth = queue_depth(school=user.school)
        scope = "school"
    else:
        raise PermissionDenied
    return JsonResponse(
        {
            "scope": scope,
            "notify_pending": depth["pending"],
            "notify_failed": depth["failed"],
            "notify_hook_failures": depth["hook_failures"],
        }
    )
