"""API exception handling: plain JSON errors with a code and request id. No stack traces."""

from django.http import Http404
from rest_framework import status
from rest_framework.exceptions import (
    AuthenticationFailed,
    NotAuthenticated,
    NotFound,
    PermissionDenied,
    Throttled,
    ValidationError,
)
from rest_framework.response import Response
from rest_framework.views import exception_handler

from school.logging_utils import current_request_id


def _request_id(context):
    request = context.get("request") if context else None
    if request is not None and getattr(request, "request_id", None):
        return request.request_id
    return current_request_id()


def api_error_body(*, code, message, request_id, extra=None):
    body = {"code": code, "message": message, "request_id": request_id}
    if extra:
        body.update(extra)
    return body


def platform_exception_handler(exc, context):
    """Map DRF/Django exceptions to {code, message, request_id}. Never include a traceback."""
    request_id = _request_id(context)

    if isinstance(exc, Throttled):
        return Response(
            api_error_body(
                code="rate_limited",
                message="Too many requests. Wait a minute and try again.",
                request_id=request_id,
            ),
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    if isinstance(exc, (NotAuthenticated, AuthenticationFailed)):
        return Response(
            api_error_body(
                code="unauthorized",
                message="Send a valid tech-team token as Authorization: Bearer <token>.",
                request_id=request_id,
            ),
            status=status.HTTP_401_UNAUTHORIZED,
        )

    if isinstance(exc, PermissionDenied):
        detail = getattr(exc, "detail", None)
        message = str(detail) if detail else "You cannot do that."
        return Response(
            api_error_body(code="forbidden", message=message, request_id=request_id),
            status=status.HTTP_403_FORBIDDEN,
        )

    if isinstance(exc, (NotFound, Http404)):
        return Response(
            api_error_body(
                code="not_found",
                message="That record was not found in the named school.",
                request_id=request_id,
            ),
            status=status.HTTP_404_NOT_FOUND,
        )

    if isinstance(exc, ValidationError):
        detail = exc.detail
        if isinstance(detail, dict) and "message" in detail:
            message = str(detail["message"])
        else:
            message = "Check the request and try again."
        code = "bad_request"
        if isinstance(detail, dict) and detail.get("code"):
            code = str(detail["code"])
        return Response(
            api_error_body(code=code, message=message, request_id=request_id),
            status=status.HTTP_400_BAD_REQUEST,
        )

    response = exception_handler(exc, context)
    if response is None:
        return Response(
            api_error_body(
                code="server_error",
                message="Something went wrong. Quote this request id when asking for help.",
                request_id=request_id,
            ),
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    # Rewrite any default DRF body into our shape (no nested detail / no stack).
    detail = response.data.get("detail") if isinstance(response.data, dict) else response.data
    message = str(detail) if detail else "Request failed."
    code = "error"
    if response.status_code == 404:
        code = "not_found"
        message = "That record was not found in the named school."
    elif response.status_code == 405:
        code = "method_not_allowed"
        message = "This endpoint is read-only. Use GET."
    return Response(
        api_error_body(code=code, message=message, request_id=request_id),
        status=response.status_code,
        headers=response.headers,
    )
