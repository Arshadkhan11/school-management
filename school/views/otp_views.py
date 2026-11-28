"""School-host authenticator enrol and verify."""

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

import django_otp
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from school.models import User
from school.otp import (
    RECOVERY_CODE_COUNT,
    coordinator_otp_encouraged,
    otp_is_locked,
    record_otp_failure,
    record_otp_success,
    school_admin_otp_required,
    user_must_use_school_otp,
)


def _allowed_for_enrol(user) -> bool:
    if user.is_platform_user or user.school_id is None:
        return False
    if user.role == User.Role.ADMIN and school_admin_otp_required():
        return True
    if user.role == User.Role.COORDINATOR:
        return True
    return False


@login_required
@require_http_methods(["GET", "POST"])
def school_otp_enroll(request):
    user = request.user
    if not _allowed_for_enrol(user):
        raise PermissionDenied
    # Already confirmed → send to verify (or home if already verified).
    if TOTPDevice.objects.filter(user=user, confirmed=True).exists():
        if user.is_verified():
            return redirect("home")
        return redirect("school_otp")

    device = TOTPDevice.objects.filter(user=user, confirmed=False).first()
    if device is None:
        device = TOTPDevice.objects.create(user=user, name="Authenticator", confirmed=False)

    codes = None
    error = ""
    if request.method == "POST":
        if otp_is_locked(request):
            error = "Too many wrong codes. Wait about 15 minutes, then try again."
        elif device.verify_token(request.POST.get("token", "")):
            device.confirmed = True
            device.save(update_fields=["confirmed"])
            django_otp.login(request, device)
            record_otp_success(request)
            StaticDevice.objects.filter(user=user).delete()
            static = StaticDevice.objects.create(user=user, name="Backup codes", confirmed=True)
            codes = []
            for _ in range(RECOVERY_CODE_COUNT):
                code = StaticToken.random_token()
                StaticToken.objects.create(device=static, token=code)
                codes.append(code)
        else:
            record_otp_failure(request)
            error = "That code is not right. Try the next one from the app."
            if otp_is_locked(request):
                error = "Too many wrong codes. Wait about 15 minutes, then try again."

    return render(
        request,
        "school/otp_enroll.html",
        {
            "device": device,
            "error": error,
            "codes": codes,
            "encouraged": user.role == User.Role.COORDINATOR,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def school_otp_verify(request):
    user = request.user
    if not user_must_use_school_otp(user) and not TOTPDevice.objects.filter(
        user=user, confirmed=True
    ).exists():
        # Teachers/parents and coordinators without a device do not use this page.
        if user.role == User.Role.COORDINATOR and coordinator_otp_encouraged(user):
            return redirect("school_otp_enroll")
        raise PermissionDenied
    if not TOTPDevice.objects.filter(user=user, confirmed=True).exists():
        return redirect("school_otp_enroll")

    error = ""
    if request.method == "POST":
        if otp_is_locked(request):
            error = "Too many wrong codes. Wait about 15 minutes, then try again."
        else:
            token = (request.POST.get("token") or "").strip()
            matched = False
            for device in django_otp.devices_for_user(user, confirmed=True):
                if device.verify_token(token):
                    django_otp.login(request, device)
                    record_otp_success(request)
                    matched = True
                    return redirect("home")
            if not matched:
                record_otp_failure(request)
                error = "That code is not right."
                if otp_is_locked(request):
                    error = "Too many wrong codes. Wait about 15 minutes, then try again."

    return render(request, "school/otp.html", {"error": error})
