"""School-host TOTP helpers (enrolment, verify, axes lockout)."""

from __future__ import annotations

from django.conf import settings

from .models import User

RECOVERY_CODE_COUNT = 10


def school_admin_otp_required() -> bool:
    """Whether school admins must enrol and verify TOTP.

    Production: always on. Local DEBUG may set DJANGO_SKIP_SCHOOL_ADMIN_OTP=1.
    Tests default off via KAROBAPAAR_TESTING / SCHOOL_ADMIN_OTP_REQUIRED=0 unless
    a test overrides the setting.
    """
    if getattr(settings, "SCHOOL_ADMIN_OTP_REQUIRED", True) is False:
        return False
    if getattr(settings, "DEBUG", False) and getattr(settings, "SKIP_SCHOOL_ADMIN_OTP", False):
        return False
    return True


def user_must_use_school_otp(user) -> bool:
    """Admins always (when required). Coordinators only after they enrol a device."""
    if not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_platform_user", False) or user.school_id is None:
        return False
    if user.role == User.Role.ADMIN:
        return school_admin_otp_required()
    if user.role == User.Role.COORDINATOR:
        # Optional: only enforce verify once they have a confirmed device.
        from django_otp import devices_for_user

        return any(True for _ in devices_for_user(user, confirmed=True))
    return False


def user_needs_otp_enrol(user) -> bool:
    if not user_must_use_school_otp(user):
        return False
    if user.role != User.Role.ADMIN:
        return False  # coordinators enrol voluntarily
    from django_otp import devices_for_user

    return not any(True for _ in devices_for_user(user, confirmed=True))


def coordinator_otp_encouraged(user) -> bool:
    if not getattr(user, "is_authenticated", False):
        return False
    if user.role != User.Role.COORDINATOR or user.school_id is None:
        return False
    from django_otp import devices_for_user

    return not any(True for _ in devices_for_user(user, confirmed=True))


def axes_credentials_for(request):
    """Username key axes expects (school-prefixed via axes_username)."""
    user = request.user
    return {"username": user.get_username()}


def otp_is_locked(request) -> bool:
    from axes.handlers.proxy import AxesProxyHandler

    return AxesProxyHandler.is_locked(request, axes_credentials_for(request))


def record_otp_failure(request) -> None:
    from axes.handlers.proxy import AxesProxyHandler

    AxesProxyHandler.user_login_failed(
        sender=None,
        request=request,
        credentials=axes_credentials_for(request),
    )


def record_otp_success(request) -> None:
    from axes.handlers.proxy import AxesProxyHandler

    AxesProxyHandler.user_logged_in(
        sender=None,
        request=request,
        user=request.user,
    )


def install_demo_totp(user, *, recovery_count=RECOVERY_CODE_COUNT):
    """Create a confirmed TOTP + recovery codes (seed / tests). Returns (device, codes, current_token)."""
    from django_otp.oath import TOTP
    from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
    from django_otp.plugins.otp_totp.models import TOTPDevice

    TOTPDevice.objects.filter(user=user).delete()
    StaticDevice.objects.filter(user=user).delete()
    device = TOTPDevice.objects.create(user=user, name="Authenticator", confirmed=True)
    static = StaticDevice.objects.create(user=user, name="Backup codes", confirmed=True)
    codes = []
    for _ in range(recovery_count):
        code = StaticToken.random_token()
        StaticToken.objects.create(device=static, token=code)
        codes.append(code)
    current = f"{TOTP(device.bin_key).token():06d}"
    return device, codes, current
