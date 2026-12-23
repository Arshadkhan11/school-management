"""Forgot password: ask for a link by email, then choose a new password.

The link is made at the moment the email is sent and is never stored. It works once,
for ``PASSWORD_RESET_TIMEOUT`` seconds, and only for a school login (not platform staff).
"""

from datetime import timedelta

from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from .authentication import plain_username
from .models import Notification, NotificationDelivery, School, SecurityEvent, User
from .signals import write_security_event
from .tenancy import tenant_context

# Per login, so nobody can fill a person's inbox by asking again and again.
WAIT_BETWEEN_LINKS = timedelta(minutes=2)
LINKS_PER_DAY = 5
# One parent email can belong to a few logins. More than this is not a family.
LOGINS_PER_EMAIL = 5


def _resettable():
    return User.objects.filter(
        school__isnull=False, is_active=True, archived_at__isnull=True
    ).exclude(role__in=User.PLATFORM_ROLES)


def find_logins(typed, school):
    """Logins that match a typed username or email, on this school's address only."""
    typed = (typed or "").strip()
    if not typed:
        return []
    people = _resettable()
    if school is not None:
        people = people.filter(school=school)
    elif not getattr(settings, "PLATFORM_HOSTED", False):
        return []
    if "@" in typed:
        return list(people.filter(email__iexact=typed).order_by("pk")[:LOGINS_PER_EMAIL])
    if school is None:
        # The single hosted address signs people in as "sunrise:A184220".
        slug, _, name = typed.partition(":")
        return list(people.filter(school__slug=slug.strip(), username__iexact=name.strip())[:1])
    return list(people.filter(username__iexact=plain_username(typed, school))[:1])


def request_links(typed, school):
    """Queue a reset email for each match. The caller must not reveal how many matched."""
    return sum(1 for user in find_logins(typed, school) if _queue_link(user))


def _queue_link(user):
    if not (user.email or "").strip() or user.school.access_state() == School.Access.BLOCKED:
        return False
    now = timezone.now()
    with tenant_context(user.school), transaction.atomic():
        # Lock the login so two requests at once cannot both pass the limit.
        User.objects.select_for_update(of=("self",)).get(pk=user.pk)
        asked = Notification.objects.filter(
            recipient=user, event_type=Notification.EventType.PASSWORD_RESET_LINK
        )
        if asked.filter(created_at__gt=now - WAIT_BETWEEN_LINKS).exists():
            return False
        if asked.filter(created_at__gt=now - timedelta(days=1)).count() >= LINKS_PER_DAY:
            return False
        key = f"pwlink:{user.pk}:{now.timestamp()}"
        notification = Notification.objects.create(
            school=user.school,
            recipient=user,
            event_type=Notification.EventType.PASSWORD_RESET_LINK,
            title="Password reset requested",
            body=(
                f"Someone asked for a link to reset the password for {user.username}. "
                "If it was not you, tell the school office."
            ),
            idempotency_key=key,
        )
        NotificationDelivery.objects.create(
            school=user.school,
            notification=notification,
            channel=NotificationDelivery.Channel.EMAIL,
            next_attempt_at=now,
            idempotency_key=f"{key}:email",
        )
    return True


def reset_url(user):
    """Built from settings, never from the request, so a forged host cannot redirect the link."""
    path = reverse(
        "password_reset_confirm",
        args=[urlsafe_base64_encode(force_bytes(user.pk)), default_token_generator.make_token(user)],
    )
    return settings.SCHOOL_URL.format(slug=user.school.slug) + path


def email_text(user):
    minutes = settings.PASSWORD_RESET_TIMEOUT // 60
    return (
        f"Someone asked to reset the {user.school.name} password for username {user.username}.\n\n"
        f"Choose a new password here:\n{reset_url(user)}\n\n"
        f"The link works once, for {minutes} minutes.\n"
        "If you did not ask for this, ignore this email. Your password has not changed.\n"
    )


def may_reset(user, school):
    """The link must be opened on the login's own school address."""
    if user is None or not _resettable().filter(pk=user.pk).exists():
        return False
    if school is None:
        return bool(getattr(settings, "PLATFORM_HOSTED", False))
    return user.school_id == school.pk


def finish_reset(user, request):
    """After the new password is saved: clear the forced change and any sign-in lock, and record it."""
    from axes.utils import reset as clear_lock

    if user.must_change_password:
        user.must_change_password = False
        user.save(update_fields=["must_change_password"])
    clear_lock(username=user.login_id)
    write_security_event(
        school=user.school,
        action=SecurityEvent.Action.PASSWORD_RESET,
        username=user.username,
        actor=user,
        request=request,
        note="Reset with an emailed link",
    )
