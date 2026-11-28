"""Extra response security headers (CSP + legacy XSS filter off)."""


class SecurityHeadersMiddleware:
    """Attach Content-Security-Policy and related headers to every response.

    CSP is deliberately strict: same-origin default, no inline scripts except
    what HTMX needs via nonces would require template changes — we allow
    'unsafe-inline' for style (existing CSS) and script only for same-origin
    static HTMX. Tighten further before go-live if needed.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        # Do not override if a view already set CSP (e.g. attachment downloads).
        if "Content-Security-Policy" not in response:
            response["Content-Security-Policy"] = (
                "default-src 'self'; "
                "base-uri 'self'; "
                "form-action 'self'; "
                "frame-ancestors 'none'; "
                "object-src 'none'; "
                "img-src 'self' data:; "
                "font-src 'self' data:; "
                "style-src 'self' 'unsafe-inline'; "
                "script-src 'self'; "
                "connect-src 'self'"
            )
        response.setdefault("X-Content-Type-Options", "nosniff")
        response.setdefault("Referrer-Policy", "same-origin")
        response.setdefault("X-Frame-Options", "DENY")
        response["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        return response
