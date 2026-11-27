from rest_framework.throttling import SimpleRateThrottle


class PlatformThrottle(SimpleRateThrottle):
    scope = "platform"

    def get_cache_key(self, request, view):
        token = getattr(request, "auth", None)
        ident = getattr(token, "pk", None) or self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class SensitiveThrottle(PlatformThrottle):
    """Stricter limit for creating users, resetting passwords, and recording payments."""

    scope = "platform_sensitive"


class SupportThrottle(PlatformThrottle):
    """Per-token limit for the read-only support lookup API."""

    scope = "support"
