"""Known demo logins for Cursor-hosted private apps (single apex host).

Passwords are fixed so the owner can exercise every role without terminal output.
Only used when PLATFORM_HOSTED is true.
"""

from __future__ import annotations

# Readable, passes MinLengthValidator(10). Private hosted demo only.
HOSTED_DEMO_PASSWORD = "demo-k4ro-2026"

# (role label, username to type on the apex login form, notes)
HOSTED_DEMO_LOGINS = (
    ("Platform superuser", "super", "Tech panel — all schools"),
    ("Platform support", "support", "Support panel"),
    ("Sunrise admin", "sunrise:A184220", "School admin flows"),
    ("Sunrise coordinator", "sunrise:C552001", "Approvals / coordination"),
    ("Sunrise management", "sunrise:M441908", "Management views"),
    ("Sunrise teacher", "sunrise:T184220", "Attendance, marks, timetable"),
    ("Sunrise parent", "sunrise:P184220", "Parent dashboard / child data"),
    ("Lakeview admin", "lakeview:A184220", "Second school (read-only window)"),
    ("Lakeview teacher", "lakeview:T184220", "Second school teacher"),
    ("Lakeview parent", "lakeview:P184220", "Second school parent"),
)


def sync_hosted_demo_passwords() -> None:
    """Set the known demo password on seeded users (idempotent)."""
    from django.conf import settings

    if not getattr(settings, "PLATFORM_HOSTED", False):
        return

    from school.models import School, User

    password = HOSTED_DEMO_PASSWORD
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
