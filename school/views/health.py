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
    """Authenticated ops metrics. School admin/coordinator or platform staff."""
    user = request.user
    if not user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    allowed = False
    if getattr(user, "is_platform_user", False):
        allowed = True
    elif user.school_id and user.role in (User.Role.ADMIN, User.Role.COORDINATOR):
        allowed = True
    if not allowed:
        raise PermissionDenied
    depth = queue_depth()
    return JsonResponse(
        {
            "notify_pending": depth["pending"],
            "notify_failed": depth["failed"],
            "notify_hook_failures": depth["hook_failures"],
        }
    )
