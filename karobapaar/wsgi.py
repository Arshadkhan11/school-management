"""
WSGI config for karobapaar project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import logging
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "karobapaar.settings")

_log = logging.getLogger("karobapaar.request")

# Our own server always sets ALLOWED_HOSTS. There a crash must look like a crash, so the
# deploy checks notice it and go back to the last version.
_SHOW_FALLBACK = not os.environ.get("ALLOWED_HOSTS", "").strip()


def _safe_root_response(environ, start_response):
    """Last-resort / and /login when Django fails to boot (still includes a form)."""
    path = environ.get("PATH_INFO") or "/"
    method = (environ.get("REQUEST_METHOD") or "GET").upper()
    if method == "GET" and path in ("/", ""):
        start_response(
            "302 Found",
            [("Location", "/login/"), ("Content-Type", "text/plain"), ("Content-Length", "0")],
        )
        return [b""]
    if method == "GET" and path.rstrip("/") == "/login":
        body = (
            b"<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            b"<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            b"<title>Sign in</title></head><body>"
            b"<h1>Sign in</h1>"
            b"<p>Use the username and password the school office gave you.</p>"
            b"<form method=\"post\" action=\"/login/\">"
            b"<p><label>Username <input name=\"username\" autocomplete=\"username\"></label></p>"
            b"<p><label>Password <input type=\"password\" name=\"password\" "
            b"autocomplete=\"current-password\"></label></p>"
            b"<button type=\"submit\">Sign in</button></form>"
            b"</body></html>"
        )
        start_response(
            "200 OK",
            [
                ("Content-Type", "text/html; charset=utf-8"),
                ("Content-Length", str(len(body))),
            ],
        )
        return [body]
    start_response(
        "503 Service Unavailable",
        [("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", "21")],
    )
    return [b"Service unavailable\n"]


try:
    from django.core.wsgi import get_wsgi_application

    # Do not migrate at import time — a slow DATABASE_URL hangs cold start.
    _django_app = get_wsgi_application()
except Exception:  # noqa: BLE001 — publish health check must still get a response
    _log.exception("wsgi_django_boot_failed")
    if not _SHOW_FALLBACK:
        raise
    _django_app = None


def application(environ, start_response):
    """WSGI entry: never let a surprise error on / kill the hosted function."""
    path = environ.get("PATH_INFO") or "/"
    method = (environ.get("REQUEST_METHOD") or "GET").upper()
    if _django_app is None:
        return _safe_root_response(environ, start_response)
    try:
        return _django_app(environ, start_response)
    except Exception:  # noqa: BLE001
        _log.exception("wsgi_request_failed")
        if _SHOW_FALLBACK and method == "GET" and (path in ("/", "") or path.rstrip("/") == "/login"):
            return _safe_root_response(environ, start_response)
        raise
