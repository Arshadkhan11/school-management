"""
ASGI config for karobapaar project.

Mirrors wsgi.py safety: do not abort the process if Django fails to boot.
"""

import logging
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "karobapaar.settings")

_log = logging.getLogger("karobapaar.request")


async def _safe_asgi(scope, receive, send):
    if scope.get("type") != "http":
        return
    path = scope.get("path") or "/"
    method = (scope.get("method") or "GET").upper()
    if method == "GET" and path in ("/", ""):
        await send(
            {
                "type": "http.response.start",
                "status": 302,
                "headers": [(b"location", b"/login/")],
            }
        )
        await send({"type": "http.response.body", "body": b""})
        return
    body = (
        b"<!doctype html><html><head><meta charset=\"utf-8\"><title>Sign in</title></head>"
        b"<body><h1>Sign in</h1>"
        b"<p>Use the username and password the school office gave you.</p>"
        b"<form method=\"post\" action=\"/login/\">"
        b"<p><label>Username <input name=\"username\"></label></p>"
        b"<p><label>Password <input type=\"password\" name=\"password\"></label></p>"
        b"<button type=\"submit\">Sign in</button></form></body></html>"
    )
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"text/html; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


try:
    from django.core.asgi import get_asgi_application

    _django_asgi = get_asgi_application()
except Exception:  # noqa: BLE001
    _log.exception("asgi_django_boot_failed")
    _django_asgi = None


async def application(scope, receive, send):
    if _django_asgi is None:
        await _safe_asgi(scope, receive, send)
        return
    try:
        await _django_asgi(scope, receive, send)
    except Exception:  # noqa: BLE001
        _log.exception("asgi_request_failed")
        path = scope.get("path") or "/"
        method = (scope.get("method") or "GET").upper()
        if method == "GET" and (path in ("/", "") or path.rstrip("/") == "/login"):
            await _safe_asgi(scope, receive, send)
            return
        raise
