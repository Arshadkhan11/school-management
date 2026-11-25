"""Liveness/readiness probe for load balancers and Compose healthchecks."""

from django.db import connection
from django.http import HttpResponse


def health(request):
    """200 only when the process and the database respond. Empty body by design."""
    try:
        connection.ensure_connection()
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:  # noqa: BLE001 — probe must not leak internals
        return HttpResponse(status=503)
    return HttpResponse(status=200)
