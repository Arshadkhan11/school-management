"""Bearer tokens for the platform API. The raw token is never stored."""

from django.utils import timezone
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed

from .models import ApiToken


class BearerTokenAuthentication(BaseAuthentication):
    def authenticate(self, request):
        header = request.META.get("HTTP_AUTHORIZATION", "")
        if not header:
            return None
        scheme, _, raw = header.partition(" ")
        if scheme.lower() != "bearer" or not raw.strip():
            raise AuthenticationFailed("Send the token as Authorization: Bearer <token>.")
        token = ApiToken.objects.filter(token_hash=ApiToken.hash_raw(raw.strip())).select_related("user").first()
        if token is None or not token.is_usable or not token.user.is_active or not token.user.is_platform_user:
            raise AuthenticationFailed("This token is not valid.")
        token.last_used_at = timezone.now()
        token.save(update_fields=["last_used_at"])
        return (token.user, token)

    def authenticate_header(self, request):
        return "Bearer"
