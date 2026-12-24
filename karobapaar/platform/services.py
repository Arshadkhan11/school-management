"""School and user changes. The panel and the API both call these functions."""

from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from school.access import can_manage_school_user, can_record_payment
from school.accounts import apply_temporary_password, generate_username
from school.models import School, SchoolSettings, SecurityEvent, SubscriptionPayment, User
from school.privacy import current_published_notice
from school.signals import write_security_event
from school.tenancy import tenant_context

from .models import ApiToken, PlatformAuditEvent

TRIAL_DAYS = 30
# Names a school may not take: our own addresses, now or later, and names that would
# look official in an email. "platform" also starts every control-panel login_id.
RESERVED_SLUGS = {
    "admin", "api", "app", "auth", "login", "account", "accounts", "platform", "internal",
    "www", "web", "blog", "docs", "help", "support", "status", "about", "contact", "sales", "billing",
    "static", "assets", "cdn", "media", "files",
    "mail", "email", "webmail", "smtp", "imap", "pop", "mx", "autodiscover", "autoconfig",
    "ns1", "ns2", "ftp", "vpn", "dev", "test", "staging", "production", "security", "abuse", "postmaster",
}


class PlatformError(Exception):
    """A change the tech team asked for is not allowed. The message is safe to show."""


def _platform(actor):
    if not getattr(actor, "is_authenticated", False) or not actor.is_platform_user or not actor.is_active:
        raise PermissionDenied


def _audit(actor, action, school, source, token_id, payload):
    # payload must never contain a password.
    PlatformAuditEvent.objects.create(
        actor=actor,
        action=action,
        school=school,
        source=source,
        token_id=token_id,
        payload=payload or {},
    )


def _clean_slug(slug):
    slug = (slug or "").strip().lower()
    if not slug or len(slug) > 40:
        raise PlatformError("Enter a short slug. It becomes the subdomain.")
    allowed = set("abcdefghijklmnopqrstuvwxyz0123456789-")
    if slug[0] == "-" or slug[-1] == "-" or any(char not in allowed for char in slug) or "--" in slug:
        raise PlatformError("Use letters, numbers, and single hyphens in the slug.")
    if slug in RESERVED_SLUGS:
        raise PlatformError("That subdomain is reserved.")
    if School.objects.filter(slug=slug).exists():
        raise PlatformError("That subdomain is already used.")
    return slug


@transaction.atomic
def create_school(*, actor, name, slug, source, token_id=None):
    _platform(actor)
    name = " ".join((name or "").split())
    if len(name) < 2:
        raise PlatformError("Enter the school name.")
    slug = _clean_slug(slug)
    today = timezone.localdate()
    school = School.objects.create(
        name=name,
        slug=slug,
        status=School.Status.TRIAL,
        trial_ends_at=today + timedelta(days=TRIAL_DAYS),
        grace_days=14,
    )
    with tenant_context(school):
        SchoolSettings.objects.create(school=school)
        username = generate_username(school, User.Role.ADMIN)
        user = User(
            school=school,
            username=username,
            full_name=f"{name} admin",
            role=User.Role.ADMIN,
        )
        password = apply_temporary_password(user)
        user.save()
        write_security_event(
            school=school,
            action=SecurityEvent.Action.USER_CREATED,
            username=username,
            actor=actor,
            note="First school admin",
        )
    _audit(
        actor,
        "school_created",
        school,
        source,
        token_id,
        {"name": name, "slug": slug, "username": username},
    )
    return {"school": school, "user": user, "username": username, "password": password}


@transaction.atomic
def update_school(*, actor, school, name, notes, grace_days, source, token_id=None):
    _platform(actor)
    name = " ".join((name or "").split())
    if len(name) < 2:
        raise PlatformError("Enter the school name.")
    try:
        grace_days = int(grace_days)
    except (TypeError, ValueError):
        raise PlatformError("Enter the number of grace days.")
    if grace_days < 0 or grace_days > 90:
        raise PlatformError("Grace days must be between 0 and 90.")
    school.name = name
    school.notes = (notes or "").strip()
    school.grace_days = grace_days
    school.save(update_fields=["name", "notes", "grace_days"])
    _audit(
        actor,
        "school_updated",
        school,
        source,
        token_id,
        {"name": name, "grace_days": grace_days},
    )
    return school


@transaction.atomic
def set_ai_limit(*, actor, school, questions, source, token_id=None):
    """Monthly AI questions for a school's teachers. 0 turns AI off."""
    _platform(actor)
    with tenant_context(school):
        row, _created = SchoolSettings.objects.get_or_create(school=school)
        if row.ai_monthly_questions == questions:
            return row
        notice = current_published_notice(school)
        # Parents must have been told who receives their child's data before anyone's yes counts.
        if questions and (notice is None or "anthropic" not in notice.body.lower()):
            raise PlatformError(
                "Publish the newest privacy notice for this school first. It tells parents which AI "
                "company is used, and asks them to choose again."
            )
        row.ai_monthly_questions = questions
        row.save(update_fields=["ai_monthly_questions"])
    _audit(actor, "school_ai_limit_changed", school, source, token_id, {"questions": questions})
    return row


@transaction.atomic
def suspend_school(*, actor, school, source, token_id=None):
    _platform(actor)
    if school.status == School.Status.SUSPENDED:
        raise PlatformError("This school is already suspended.")
    school.status = School.Status.SUSPENDED
    school.save(update_fields=["status"])
    _audit(actor, "school_suspended", school, source, token_id, {})
    return school


@transaction.atomic
def reactivate_school(*, actor, school, source, token_id=None):
    _platform(actor)
    if school.status not in (School.Status.SUSPENDED, School.Status.CANCELLED):
        raise PlatformError("This school is not suspended.")
    school.status = School.Status.ACTIVE if school.paid_until else School.Status.TRIAL
    school.save(update_fields=["status"])
    _audit(actor, "school_reactivated", school, source, token_id, {"status": school.status})
    return school


@transaction.atomic
def mark_paid(*, actor, school, amount, reference, months, source, token_id=None, paid_on=None):
    if not can_record_payment(actor):
        raise PermissionDenied
    reference = " ".join((reference or "").split())
    if not reference:
        raise PlatformError("Enter a payment reference.")
    try:
        months = int(months)
        amount = Decimal(str(amount))
    except (TypeError, ValueError, ArithmeticError):
        raise PlatformError("Enter the amount and the number of months.")
    if months < 1 or months > 36:
        raise PlatformError("Enter between 1 and 36 months.")
    if amount <= 0:
        raise PlatformError("Enter an amount greater than zero.")
    today = timezone.localdate()
    paid_on = paid_on or today
    anchor = school.paid_until if school.paid_until and school.paid_until > today else today
    period_end = school.extend_paid_until(months, today)
    school.status = School.Status.ACTIVE
    school.paid_until = period_end
    school.save(update_fields=["status", "paid_until"])
    with tenant_context(school):
        SubscriptionPayment.objects.create(
            school=school,
            amount=amount,
            paid_on=paid_on,
            period_start=anchor,
            period_end=period_end,
            reference=reference,
            recorded_by=actor,
        )
    _audit(
        actor,
        "payment_recorded",
        school,
        source,
        token_id,
        {"amount": str(amount), "months": months, "reference": reference, "paid_until": period_end.isoformat()},
    )
    return school


@transaction.atomic
def create_school_user(*, actor, school, role, full_name, email="", phone="", source, token_id=None):
    _platform(actor)
    if role not in User.SCHOOL_ROLES:
        raise PlatformError("Choose a school role.")
    full_name = " ".join((full_name or "").split())
    if len(full_name) < 2:
        raise PlatformError("Enter the person's name.")
    with tenant_context(school):
        username = generate_username(school, role)
        user = User(
            school=school,
            username=username,
            full_name=full_name,
            email=(email or "").strip().lower(),
            phone=(phone or "").strip(),
            role=role,
        )
        password = apply_temporary_password(user)
        user.save()
        write_security_event(
            school=school,
            action=SecurityEvent.Action.USER_CREATED,
            username=username,
            actor=actor,
            note=role,
        )
    _audit(
        actor,
        "user_created",
        school,
        source,
        token_id,
        {"username": username, "role": role},
    )
    return {"user": user, "username": username, "password": password}


@transaction.atomic
def set_user_active(*, actor, user, active, source, token_id=None, school_admin=False):
    if school_admin:
        if not can_manage_school_user(actor, user):
            raise PermissionDenied
    else:
        _platform(actor)
        if user.school_id is None or user.is_platform_user:
            raise PlatformError("That is not a school user.")
    if user.pk == actor.pk:
        raise PlatformError("You cannot change your own access here.")
    user.is_active = bool(active)
    user.save(update_fields=["is_active"])
    action = SecurityEvent.Action.USER_REACTIVATED if active else SecurityEvent.Action.USER_DEACTIVATED
    write_security_event(
        school=user.school,
        action=action,
        username=user.username,
        actor=actor,
    )
    if not school_admin:
        _audit(
            actor,
            "user_reactivated" if active else "user_deactivated",
            user.school,
            source,
            token_id,
            {"username": user.username},
        )
    return user


@transaction.atomic
def reset_password(*, actor, user, source, token_id=None, school_admin=False):
    if school_admin:
        if not can_manage_school_user(actor, user):
            raise PermissionDenied
    else:
        _platform(actor)
        if user.school_id is None or user.is_platform_user:
            raise PlatformError("That is not a school user.")
    password = apply_temporary_password(user)
    user.save(update_fields=["password", "must_change_password"])
    write_security_event(
        school=user.school,
        action=SecurityEvent.Action.PASSWORD_RESET,
        username=user.username,
        actor=actor,
    )
    if not school_admin:
        _audit(
            actor,
            "password_reset",
            user.school,
            source,
            token_id,
            {"username": user.username},
        )
    return password


@transaction.atomic
def reset_otp(*, actor, user, source, token_id=None):
    """Platform staff only. Never available to school admins (including peer admins)."""
    if not getattr(actor, "is_platform_user", False):
        raise PermissionDenied
    if getattr(actor, "role", "") not in (
        User.Role.PLATFORM_SUPERUSER,
        User.Role.PLATFORM_SUPPORT,
    ):
        raise PermissionDenied
    if user.is_platform_user:
        # Platform accounts keep the existing superuser-only policy.
        if getattr(actor, "role", "") != User.Role.PLATFORM_SUPERUSER:
            raise PermissionDenied
    from django_otp.plugins.otp_static.models import StaticDevice
    from django_otp.plugins.otp_totp.models import TOTPDevice

    TOTPDevice.objects.filter(user=user).delete()
    StaticDevice.objects.filter(user=user).delete()
    write_security_event(
        school=user.school,
        action=SecurityEvent.Action.OTP_RESET,
        username=user.username,
        actor=actor,
    )
    _audit(
        actor,
        "otp_reset",
        user.school,
        source,
        token_id,
        {"username": user.username, "role": user.role},
    )
    return user


def create_api_token(*, actor, name):
    _platform(actor)
    if settings.REQUIRE_OTP and not actor.is_verified():
        raise PermissionDenied("Confirm the authenticator code before creating a token.")
    name = " ".join((name or "").split()) or "Token"
    import secrets

    raw = secrets.token_urlsafe(32)
    token = ApiToken.objects.create(
        user=actor,
        name=name[:80],
        token_hash=ApiToken.hash_raw(raw),
        expires_at=timezone.now() + timedelta(days=90),
    )
    _audit(actor, "token_created", None, PlatformAuditEvent.Source.PANEL, token.pk, {"name": token.name})
    return token, raw


@transaction.atomic
def revoke_api_token(*, actor, token):
    _platform(actor)
    if token.user_id != actor.pk:
        raise PermissionDenied
    if token.revoked_at is None:
        token.revoked_at = timezone.now()
        token.save(update_fields=["revoked_at"])
        _audit(actor, "token_revoked", None, PlatformAuditEvent.Source.PANEL, token.pk, {"name": token.name})
    return token


def password_error_is_validation(exc):
    return isinstance(exc, ValidationError)
