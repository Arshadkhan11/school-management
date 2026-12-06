"""One-time platform bootstrap for Cursor-hosted deploys.

Creates (or optionally resets) platform user ``super`` from PLATFORM_BOOTSTRAP_PASSWORD.
Never skips two-factor — the user must enrol an authenticator after sign-in.
Never writes passwords into source or templates.
"""

from __future__ import annotations

import os


def _clear_otp_devices(user) -> None:
    from django_otp import devices_for_user

    for device in list(devices_for_user(user)):
        device.delete()


def ensure_platform_bootstrap() -> None:
    """Create or force-reset platform ``super`` from PLATFORM_BOOTSTRAP_PASSWORD."""
    from django.conf import settings

    if not getattr(settings, "PLATFORM_HOSTED", False):
        return

    password = (os.environ.get("PLATFORM_BOOTSTRAP_PASSWORD") or "").strip()
    if not password:
        return

    from school.models import User

    force = os.environ.get("PLATFORM_BOOTSTRAP_FORCE", "") == "1"
    user = User.objects.filter(school__isnull=True, username="super").first()

    if user is None:
        if User.objects.filter(school__isnull=True).exists() and not force:
            return
        user = User(
            username="super",
            full_name="Platform Admin",
            email="platform@example.com",
            role=User.Role.PLATFORM_SUPERUSER,
            school=None,
            must_change_password=True,
            is_staff=True,
            can_record_payment=False,
        )
        user.set_password(password)
        user.save()
        return

    if force:
        user.set_password(password)
        user.must_change_password = True
        user.is_active = True
        user.save(update_fields=["password", "must_change_password", "is_active"])
        _clear_otp_devices(user)
