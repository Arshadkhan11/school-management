import os

from django.conf import settings
from django.utils import timezone

from .models import School
from .navigation import navigation_for
from .notify import unread_count


def shell(request):
    banner_text = (os.environ.get("TEST_BANNER_TEXT") or "").strip()
    base = {
        "test_banner_text": banner_text,
        "notification_unread": 0,
        "brand_name": settings.BRAND_NAME,
        "support_email": settings.SUPPORT_EMAIL,
        "support_hours": settings.SUPPORT_HOURS,
        "legal_entity": settings.LEGAL_ENTITY,
        "styleguide_lede": (
            f"Every shared part of the {settings.BRAND_NAME} interface. "
            "Use this page to check the look."
        ),
    }
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return base
    items, bottom, more = navigation_for(user, request)
    hour = timezone.localtime().hour
    if hour < 12:
        greeting = "Good morning"
    elif hour < 17:
        greeting = "Good afternoon"
    else:
        greeting = "Good evening"
    school = getattr(request, "school", None)
    read_only = bool(school and school.access_state() == School.Access.READ_ONLY)
    notify_unread = 0
    if school is not None and not getattr(user, "is_platform_user", False):
        try:
            notify_unread = unread_count(user)
        except Exception:  # noqa: BLE001 — never break the shell for notify
            notify_unread = 0
    return {
        **base,
        "greeting": greeting,
        "nav_items": items,
        "bottom_nav": bottom,
        "more_nav": more,
        "more_active": any(item["active"] for item in more),
        "today": timezone.localdate(),
        # base.html shows the unpaid banner from this. Views must not pass their own "read_only".
        "read_only": read_only,
        "notification_unread": notify_unread,
    }
