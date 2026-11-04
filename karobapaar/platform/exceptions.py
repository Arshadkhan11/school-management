from rest_framework.exceptions import Throttled
from rest_framework.views import exception_handler


def platform_exception_handler(exc, context):
    if isinstance(exc, Throttled):
        exc.detail = "Too many requests. Wait a minute and try again."
    return exception_handler(exc, context)
