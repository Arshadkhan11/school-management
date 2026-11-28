"""Liveness/readiness probe for load balancers and Compose healthchecks."""

from django.db import connection
from django.http import HttpResponse

from school.notify import queue_depth


def health(request):
    """200 only when the process and the database respond. Empty body by design.

    Notify queue depth and hook-failure counts are exposed as response headers
    so monitors can alert without changing the empty-body health contract.
    """
    try:
        connection.ensure_connection()
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:  # noqa: BLE001 — probe must not leak internals
        return HttpResponse(status=503)
    response = HttpResponse(status=200)
    try:
        depth = queue_depth()
        response["X-Notify-Pending"] = str(depth["pending"])
        response["X-Notify-Failed"] = str(depth["failed"])
        response["X-Notify-Hook-Failures"] = str(depth["hook_failures"])
    except Exception:  # noqa: BLE001
        response["X-Notify-Pending"] = "-1"
        response["X-Notify-Failed"] = "-1"
        response["X-Notify-Hook-Failures"] = "-1"
    return response
