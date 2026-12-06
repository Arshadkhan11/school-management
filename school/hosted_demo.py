"""Hosted private-demo helpers for the Cursor apex host.

Passwords are never stored in source. When the bound secret HOSTED_DEMO_PASSWORD
is set, seeded demo accounts can be synced to that value at boot. When it is
unset, sync is a no-op and OTP gates stay on.
"""

from __future__ import annotations

import os

# Usernames only — never ship passwords. Shared with the owner in chat after publish.
HOSTED_DEMO_USERNAMES = (
    ("Platform superuser", "super"),
    ("Platform support", "support"),
    ("Sunrise admin", "sunrise:A184220"),
    ("Sunrise coordinator", "sunrise:C552001"),
    ("Sunrise management", "sunrise:M441908"),
    ("Sunrise teacher", "sunrise:T184220"),
    ("Sunrise parent", "sunrise:P184220"),
    ("Lakeview admin", "lakeview:A184220"),
    ("Lakeview teacher", "lakeview:T184220"),
    ("Lakeview parent", "lakeview:P184220"),
)

# Keep the old name as an alias for any imports that list usernames only.
HOSTED_DEMO_LOGINS = HOSTED_DEMO_USERNAMES


def hosted_demo_password() -> str:
    """Return the bound demo password, or empty when the secret is not set."""
    return (os.environ.get("HOSTED_DEMO_PASSWORD") or "").strip()


def hosted_demo_enabled() -> bool:
    """True only when PLATFORM_HOSTED and a demo password secret is present."""
    from django.conf import settings

    if not getattr(settings, "PLATFORM_HOSTED", False):
        return False
    return bool(hosted_demo_password())


def sync_hosted_demo_passwords() -> None:
    """Apply HOSTED_DEMO_PASSWORD to seeded users when the secret is set."""
    password = hosted_demo_password()
    if not password:
        return
    from django.conf import settings

    if not getattr(settings, "PLATFORM_HOSTED", False):
        return

    from school.models import User

    updates = [
        (None, "super"),
        (None, "support"),
        ("sunrise", "A184220"),
        ("sunrise", "C552001"),
        ("sunrise", "M441908"),
        ("sunrise", "T184220"),
        ("sunrise", "T902114"),
        ("sunrise", "P184220"),
        ("sunrise", "P902114"),
        ("lakeview", "A184220"),
        ("lakeview", "C773640"),
        ("lakeview", "M441908"),
        ("lakeview", "T184220"),
        ("lakeview", "P184220"),
        ("lakeview", "P902114"),
    ]
    for school_slug, username in updates:
        if school_slug is None:
            user = User.objects.filter(school__isnull=True, username=username).first()
        else:
            user = User.objects.filter(school__slug=school_slug, username=username).first()
        if user is None:
            continue
        user.set_password(password)
        user.must_change_password = False
        user.save(update_fields=["password", "must_change_password"])
