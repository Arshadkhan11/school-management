from django.conf import settings
from rest_framework.permissions import BasePermission


class IsPlatformUser(BasePermission):
    message = "This API is for the tech team."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated or not user.is_active:
            return False
        if not getattr(user, "is_platform_user", False):
            return False
        # When two-factor is on, a session that has not passed it cannot call the API. A bearer token can.
        if not settings.REQUIRE_OTP:
            return True
        if isinstance(getattr(request, "auth", None), type(None)) or request.auth is None:
            verified = getattr(user, "is_verified", None)
            return bool(callable(verified) and verified())
        return True
