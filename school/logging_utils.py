"""Structured JSON logging helpers (stdlib only — no extra logging packages)."""

from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

# Current request id for this async/task context. Middleware sets it; filters read it.
_request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

# Keys / patterns that must never appear in log records or formatted output.
_SENSITIVE_KEY_FRAGMENTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "cookie",
    "session",
    "csrf",
    "api_key",
    "apikey",
    "credential",
    "temporary_password",
    "temp_password",
)

# Student / parent PII field names we refuse to echo even if a caller slips them in.
_PII_KEY_FRAGMENTS = (
    "full_name",
    "student_name",
    "parent_name",
    "phone",
    "mobile",
    "email",
    "contact",
    "guardian",
)

_REDACTED = "[redacted]"

# Rough password / token shaped values in free text.
_SECRET_VALUE_RE = re.compile(
    r"(?i)(password|passwd|secret|token|authorization|cookie|sessionid)\s*[:=]\s*\S+"
)


def current_request_id() -> str:
    return _request_id_var.get() or "-"


@contextmanager
def request_id_context(request_id: str):
    """Bind request_id for the duration of a request (every log line + Sentry)."""
    token = _request_id_var.set(request_id or "-")
    try:
        yield request_id
    finally:
        _request_id_var.reset(token)


def _key_is_sensitive(key: str) -> bool:
    lowered = key.lower().replace("-", "_")
    return any(frag in lowered for frag in (*_SENSITIVE_KEY_FRAGMENTS, *_PII_KEY_FRAGMENTS))


def scrub_value(value):
    if isinstance(value, dict):
        return {k: (_REDACTED if _key_is_sensitive(str(k)) else scrub_value(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_value(v) for v in value]
    if isinstance(value, str):
        return _SECRET_VALUE_RE.sub(r"\1=[redacted]", value)
    return value


class RequestContextFilter(logging.Filter):
    """Copy request-scoped attributes onto every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        # Prefer the active request context so every logger during the request carries the id.
        if not getattr(record, "request_id", None) or record.request_id in ("", "-"):
            record.request_id = current_request_id()
        for attr, default in (
            ("request_id", "-"),
            ("school_slug", "-"),
            ("user_id", "-"),
            ("path", "-"),
            ("method", "-"),
            ("status_code", 0),
            ("duration_ms", 0),
            ("client_ip", "-"),
        ):
            if not hasattr(record, attr):
                setattr(record, attr, default)
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": scrub_value(record.getMessage()),
            "request_id": getattr(record, "request_id", None) or current_request_id(),
            "school_slug": getattr(record, "school_slug", "-"),
            "user_id": getattr(record, "user_id", "-"),
            "path": getattr(record, "path", "-"),
            "method": getattr(record, "method", "-"),
            "status": getattr(record, "status_code", 0),
            "duration_ms": getattr(record, "duration_ms", 0),
            "client_ip": getattr(record, "client_ip", "-"),
        }
        if record.exc_info:
            payload["exc_info"] = scrub_value(self.formatException(record.exc_info))
        # Never echo request bodies or Authorization headers even if a caller stuffed them in.
        for banned in ("body", "request_body", "authorization", "cookie", "cookies", "password", "token"):
            payload.pop(banned, None)
        return json.dumps(payload, ensure_ascii=False)
