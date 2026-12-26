"""Tech-team panel. Actions call platform.services so they match the API."""

from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

import django_otp
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from school.access import can_record_payment
from school.calendar import school_settings
from school.models import AiUsage, School, SubscriptionPayment, User
from school.tenancy import tenant_context

from .forms import PaymentForm, SchoolCreateForm, SchoolUpdateForm, SchoolUserForm, TokenForm
from .models import ApiToken, PlatformAuditEvent
from .services import (
    PlatformError,
    create_api_token,
    create_school,
    create_school_user,
    mark_paid,
    reactivate_school,
    reset_otp,
    reset_password,
    revoke_api_token,
    set_ai_limit,
    set_user_active,
    suspend_school,
    update_school,
)


def platform_required(view):
    @login_required
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_platform_user:
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapper


ENDING_DAYS = 14
ACCESS_TONES = {
    School.Access.FULL: "ready",
    School.Access.READ_ONLY: "attention",
    School.Access.BLOCKED: "problem",
}


def _panel(source=PlatformAuditEvent.Source.PANEL):
    return source


def school_list(request):
    return _school_list(request)


@platform_required
def _school_list(request):
    today = timezone.localdate()
    query = request.GET.get("q", "").strip()
    chosen = request.GET.get("status", "")
    schools = []
    totals = {"all": 0, "trial": 0, "active": 0, "ending": 0, "stopped": 0}
    for school in School.objects.order_by("name"):
        state = school.access_state(today)
        # The date access runs out: paid schools by payment, trials by trial end.
        ends = school.paid_until or (
            school.trial_ends_at if school.status == School.Status.TRIAL else None
        )
        days_left = (ends - today).days if ends else None
        stopped = school.status in (School.Status.SUSPENDED, School.Status.CANCELLED)
        marks = {"all"}
        if school.status in totals:
            marks.add(school.status)
        if stopped:
            marks.add("stopped")
        elif days_left is not None and days_left <= ENDING_DAYS:
            marks.add("ending")
        for mark in marks:
            totals[mark] += 1
        if chosen in totals and chosen not in marks:
            continue
        if query and query.lower() not in f"{school.name} {school.slug}".lower():
            continue
        schools.append(
            {
                "school": school,
                "access": School.Access(state).label,
                "access_tone": ACCESS_TONES[state],
                "ends": ends,
                "days_left": days_left,
                "ending": "ending" in marks,
            }
        )
    labels = (
        ("all", "All schools"),
        ("trial", "On trial"),
        ("active", "Active"),
        ("ending", "Ending soon or past due"),
        ("stopped", "Suspended or cancelled"),
    )
    chosen = chosen if chosen in totals else "all"
    return render(
        request,
        "platform/schools.html",
        {
            "schools": schools,
            "query": query,
            "chosen": chosen,
            "tiles": [
                {"key": key, "label": label, "count": totals[key]} for key, label in labels
            ],
        },
    )


@platform_required
def school_create(request):
    form = SchoolCreateForm(request.POST or None)
    revealed = None
    if request.method == "POST" and form.is_valid():
        try:
            revealed = create_school(
                actor=request.user,
                name=form.cleaned_data["name"],
                slug=form.cleaned_data["slug"],
                source=_panel(),
            )
        except PlatformError as exc:
            form.add_error(None, str(exc))
        else:
            return render(
                request,
                "platform/revealed.html",
                {
                    "title": "School created",
                    "lede": f"{revealed['school'].name} is on {revealed['school'].slug}.",
                    "username": revealed["username"],
                    "password": revealed["password"],
                    "next_url": revealed["school"].pk,
                    "next_name": "platform_school",
                },
            )
    return render(
        request,
        "school/form.html",
        {"title": "New school", "lede": "The first school admin is created with a temporary password.", "form": form, "submit_label": "Create school"},
    )


@platform_required
def school_detail(request, pk):
    school = get_object_or_404(School, pk=pk)
    users = User.objects.filter(school=school).order_by("role", "username")
    with tenant_context(school):
        payments = list(SubscriptionPayment.objects.filter(school=school))
        from school.models import PrivacyNotice
        from school.privacy import copy_draft_to_school, current_published_notice, ensure_platform_draft

        ensure_platform_draft(actor=request.user)
        ai_limit = school_settings(school).ai_monthly_questions
        ai_usage = AiUsage.objects.filter(school=school).order_by("-month").first()
        notice = current_published_notice(school)
        drafts = list(PrivacyNotice.objects.filter(school=school).order_by("-pk")[:5])
    return render(
        request,
        "platform/school_detail.html",
        {
            "school": school,
            "access": School.Access(school.access_state()).label,
            "users": users,
            "payments": payments,
            "can_pay": can_record_payment(request.user),
            "is_superuser": request.user.role == User.Role.PLATFORM_SUPERUSER,
            "can_reset_otp": settings.REQUIRE_OTP and request.user.is_platform_user,
            "ai_limit": ai_limit,
            "ai_usage": ai_usage,
            "ai_key_set": bool(settings.AI_API_KEY),
            "privacy_notice": notice,
            "privacy_drafts": drafts,
        },
    )


@platform_required
def school_edit(request, pk):
    school = get_object_or_404(School, pk=pk)
    with tenant_context(school):
        ai_questions = school_settings(school).ai_monthly_questions
    form = SchoolUpdateForm(
        request.POST or None,
        initial={
            "name": school.name,
            "notes": school.notes,
            "grace_days": school.grace_days,
            "ai_monthly_questions": ai_questions,
        },
    )
    if request.method == "POST" and form.is_valid():
        try:
            if form.cleaned_data["ai_monthly_questions"] is not None:
                set_ai_limit(
                    actor=request.user,
                    school=school,
                    questions=form.cleaned_data["ai_monthly_questions"],
                    source=_panel(),
                )
            update_school(
                actor=request.user,
                school=school,
                name=form.cleaned_data["name"],
                notes=form.cleaned_data["notes"],
                grace_days=form.cleaned_data["grace_days"],
                source=_panel(),
            )
        except PlatformError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, "School saved.")
            return redirect("platform_school", pk=school.pk)
    return render(
        request,
        "school/form.html",
        {"title": f"Edit {school.name}", "lede": "The subdomain stays the same.", "form": form, "submit_label": "Save school"},
    )


@platform_required
def school_pay(request, pk):
    school = get_object_or_404(School, pk=pk)
    if not can_record_payment(request.user):
        raise PermissionDenied
    form = PaymentForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            mark_paid(
                actor=request.user,
                school=school,
                amount=form.cleaned_data["amount"],
                reference=form.cleaned_data["reference"],
                months=form.cleaned_data["months"],
                source=_panel(),
            )
        except (PlatformError, PermissionDenied) as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, "Payment recorded. The school is active.")
            return redirect("platform_school", pk=school.pk)
    return render(
        request,
        "school/form.html",
        {
            "title": f"Mark {school.name} as paid",
            "lede": "The paid-until date moves forward from today, or from the current date if that is later.",
            "form": form,
            "submit_label": "Record payment",
        },
    )


@platform_required
@require_POST
def school_suspend(request, pk):
    school = get_object_or_404(School, pk=pk)
    try:
        suspend_school(actor=request.user, school=school, source=_panel())
        messages.success(request, f"{school.name} is suspended.")
    except PlatformError as exc:
        messages.error(request, str(exc))
    return redirect("platform_school", pk=pk)


@platform_required
@require_POST
def school_reactivate(request, pk):
    school = get_object_or_404(School, pk=pk)
    try:
        reactivate_school(actor=request.user, school=school, source=_panel())
        messages.success(request, f"{school.name} is active again.")
    except PlatformError as exc:
        messages.error(request, str(exc))
    return redirect("platform_school", pk=pk)


@platform_required
def user_create(request, pk):
    school = get_object_or_404(School, pk=pk)
    form = SchoolUserForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            result = create_school_user(
                actor=request.user,
                school=school,
                role=form.cleaned_data["role"],
                full_name=form.cleaned_data["full_name"],
                email=form.cleaned_data["email"],
                phone=form.cleaned_data["phone"],
                source=_panel(),
            )
        except PlatformError as exc:
            form.add_error(None, str(exc))
        else:
            return render(
                request,
                "platform/revealed.html",
                {
                    "title": "User created",
                    "lede": f"{result['user'].full_name} can sign in at {school.slug}.",
                    "username": result["username"],
                    "password": result["password"],
                    "next_url": school.pk,
                    "next_name": "platform_school",
                },
            )
    return render(
        request,
        "school/form.html",
        {"title": f"New user at {school.name}", "lede": "The username is generated. The password is shown once.", "form": form, "submit_label": "Create user"},
    )


@platform_required
@require_POST
def user_reset(request, pk):
    user = get_object_or_404(User, pk=pk)
    try:
        password = reset_password(actor=request.user, user=user, source=_panel())
    except (PlatformError, PermissionDenied) as exc:
        messages.error(request, str(exc))
        return redirect("platform_schools")
    return render(
        request,
        "platform/revealed.html",
        {
            "title": "Password reset",
            "lede": f"Give this to {user.full_name} once.",
            "username": user.username,
            "password": password,
            "next_url": user.school_id,
            "next_name": "platform_school",
        },
    )


@platform_required
@require_POST
def user_active(request, pk, active):
    user = get_object_or_404(User, pk=pk)
    try:
        set_user_active(actor=request.user, user=user, active=active, source=_panel())
        messages.success(request, f"{user.username} is {'active' if active else 'inactive'}.")
    except (PlatformError, PermissionDenied) as exc:
        messages.error(request, str(exc))
    if user.school_id:
        return redirect("platform_school", pk=user.school_id)
    return redirect("platform_schools")


@platform_required
@require_POST
def user_otp_reset(request, pk):
    user = get_object_or_404(User, pk=pk)
    try:
        reset_otp(actor=request.user, user=user, source=_panel())
        messages.success(request, f"Two-factor sign-in was reset for {user.username}.")
    except PermissionDenied:
        messages.error(request, "Only platform staff can reset two-factor sign-in.")
    if user.school_id:
        return redirect("platform_school", pk=user.school_id)
    return redirect("platform_schools")


@platform_required
def tokens(request):
    revealed = ""
    form = TokenForm(request.POST or None)
    if request.method == "POST" and "revoke" in request.POST:
        token = get_object_or_404(ApiToken, pk=request.POST.get("revoke"), user=request.user)
        revoke_api_token(actor=request.user, token=token)
        messages.success(request, f"{token.name} was revoked.")
        return redirect("platform_tokens")
    if request.method == "POST" and form.is_valid():
        try:
            token, revealed = create_api_token(actor=request.user, name=form.cleaned_data["name"])
        except PermissionDenied as exc:
            form.add_error(None, str(exc))
        else:
            form = TokenForm()
            messages.success(request, f"{token.name} is ready. Copy the token now.")
    return render(
        request,
        "platform/tokens.html",
        {"form": form, "tokens": request.user.api_tokens.all(), "revealed": revealed},
    )


@platform_required
def audit_list(request):
    events = PlatformAuditEvent.objects.select_related("actor", "school")[:200]
    return render(request, "platform/audit.html", {"events": events})


@login_required
def otp_enroll(request):
    if not request.user.is_platform_user:
        raise PermissionDenied
    device = TOTPDevice.objects.filter(user=request.user, confirmed=False).first()
    if device is None and not TOTPDevice.objects.filter(user=request.user, confirmed=True).exists():
        device = TOTPDevice.objects.create(user=request.user, name="Authenticator", confirmed=False)
    if device is None:
        return redirect("platform_otp")
    codes = None
    error = ""
    if request.method == "POST":
        if device.verify_token(request.POST.get("token", "")):
            device.confirmed = True
            device.save(update_fields=["confirmed"])
            django_otp.login(request, device)
            static = StaticDevice.objects.create(user=request.user, name="Backup codes", confirmed=True)
            codes = []
            for _ in range(8):
                code = StaticToken.random_token()
                StaticToken.objects.create(device=static, token=code)
                codes.append(code)
        else:
            error = "That code is not right. Try the next one from the app."
    return render(
        request,
        "platform/otp_enroll.html",
        {"device": device, "error": error, "codes": codes},
    )


@login_required
def otp_verify(request):
    if not request.user.is_platform_user:
        raise PermissionDenied
    error = ""
    if request.method == "POST":
        token = (request.POST.get("token") or "").strip()
        for device in django_otp.devices_for_user(request.user, confirmed=True):
            if device.verify_token(token):
                django_otp.login(request, device)
                return redirect("platform_schools")
        error = "That code is not right."
    return render(request, "platform/otp.html", {"error": error})


@platform_required
@require_POST
def school_privacy_copy(request, pk):
    from school.privacy import copy_draft_to_school, publish_notice

    school = get_object_or_404(School, pk=pk)
    with tenant_context(school):
        notice = copy_draft_to_school(school=school, actor=request.user)
        if request.POST.get("publish") == "1":
            publish_notice(school=school, notice=notice, actor=request.user)
            messages.success(request, "Privacy notice copied and published (still marked DRAFT in the text).")
        else:
            messages.success(request, "Privacy notice draft copied to this school.")
    return redirect("platform_school", pk=pk)


@platform_required
@require_POST
def school_data_export(request, pk):
    from school.data_rights import DataRightsError, request_school_export

    school = get_object_or_404(School, pk=pk)
    ref = (request.POST.get("request_reference") or "").strip()
    try:
        job = request_school_export(actor=request.user, school=school, request_reference=ref)
    except (DataRightsError, PermissionDenied) as exc:
        messages.error(request, getattr(exc, "message", str(exc)))
        return redirect("platform_school", pk=pk)
    messages.success(
        request,
        f"Export ready. One-time download token ends {job.expires_at}. Use the download button once.",
    )
    return redirect("platform_export_download", token=job.token)


@platform_required
def export_download(request, token):
    from pathlib import Path

    from django.http import FileResponse

    from school.data_rights import DataRightsError, get_export_for_download

    try:
        job = get_export_for_download(actor=request.user, token=token)
    except (DataRightsError, PermissionDenied) as exc:
        messages.error(request, getattr(exc, "message", str(exc)))
        return redirect("platform_schools")
    path = Path(job.file_path)
    return FileResponse(path.open("rb"), as_attachment=True, filename=path.name)


@platform_required
@require_POST
def school_child_delete_hold(request, pk):
    from school.data_rights import DataRightsError, start_child_deletion_hold
    from school.models import Student

    school = get_object_or_404(School, pk=pk)
    with tenant_context(school):
        student = get_object_or_404(Student, pk=request.POST.get("student"), school=school)
        try:
            hold = start_child_deletion_hold(
                actor=request.user,
                school=school,
                student=student,
                request_reference=request.POST.get("request_reference", ""),
            )
        except (DataRightsError, PermissionDenied) as exc:
            messages.error(request, getattr(exc, "message", str(exc)))
            return redirect("platform_school", pk=pk)
    messages.success(request, f"Child deletion on hold until {hold.hold_until.date()}.")
    return redirect("platform_school", pk=pk)


@platform_required
@require_POST
def school_delete_hold(request, pk):
    from school.data_rights import DataRightsError, start_school_deletion_hold

    from school.data_rights import signoff_school_deletion

    school = get_object_or_404(School, pk=pk)
    checklist = {
        "backups_noted": request.POST.get("backups_noted") == "on",
        "admin_confirmed": request.POST.get("admin_confirmed") == "on",
        "retention_noted": True,
        "retention_days": int(getattr(settings, "DATA_RETENTION_DAYS", 365)),
        "backup_retention_days": int(getattr(settings, "BACKUP_RETENTION_DAYS", 14)),
    }
    try:
        hold = start_school_deletion_hold(
            actor=request.user,
            school=school,
            request_reference=request.POST.get("request_reference", ""),
            checklist=checklist,
        )
        if checklist["backups_noted"] and checklist["admin_confirmed"]:
            signoff_school_deletion(actor=request.user, hold=hold, checklist=checklist)
    except (DataRightsError, PermissionDenied) as exc:
        messages.error(request, getattr(exc, "message", str(exc)))
        return redirect("platform_school", pk=pk)
    messages.success(request, f"School deletion on hold until {hold.hold_until.date()}.")
    return redirect("platform_school", pk=pk)
