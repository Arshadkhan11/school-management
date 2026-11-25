import os

from django.utils import timezone

from .models import School
from .navigation import navigation_for


def shell(request):
    banner_text = (os.environ.get("TEST_BANNER_TEXT") or "").strip()
    base = {"test_banner_text": banner_text}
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
    return {
        **base,
        "greeting": greeting,
        "nav_items": items,
        "bottom_nav": bottom,
        "more_nav": more,
        "more_active": any(item["active"] for item in more),
        "today": timezone.localdate(),
        "read_only": read_only,
    }
