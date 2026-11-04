"""Login and lockout records. The password is never written here."""

from django.contrib.auth.signals import user_logged_in, user_login_failed
from django.dispatch import receiver

from .models import SecurityEvent


def client_ip(request):
    if request is None:
        return ""
    return (request.META.get("REMOTE_ADDR") or "")[:64]


def write_security_event(*, school, action, username="", actor=None, request=None, note=""):
    actor_id = getattr(actor, "pk", None)
    SecurityEvent.unscoped.create(
        school=school,
        actor_id=actor_id,
        username=(username or "")[:150],
        action=action,
        ip_address=client_ip(request),
        note=(note or "")[:200],
    )


@receiver(user_login_failed)
def on_login_failed(sender, credentials, request, **kwargs):
    typed = (credentials or {}).get("username") or (credentials or {}).get("login_id") or ""
    school = getattr(request, "school", None)
    write_security_event(
        school=school,
        action=SecurityEvent.Action.LOGIN_FAILED,
        username=str(typed),
        request=request,
    )


@receiver(user_logged_in)
def on_logged_in(sender, request, user, **kwargs):
    write_security_event(
        school=user.school,
        action=SecurityEvent.Action.LOGIN_SUCCEEDED,
        username=user.username,
        actor=user,
        request=request,
    )
    # Platform staff sit at a shared computer more often than a school office.
    if user.is_platform_user:
        request.session.set_expiry(8 * 60 * 60)
    else:
        request.session.set_expiry(14 * 24 * 60 * 60)


def on_user_locked_out(sender, request, username, **kwargs):
    school = getattr(request, "school", None)
    write_security_event(
        school=school,
        action=SecurityEvent.Action.LOCKOUT,
        username=str(username or ""),
        request=request,
        note="Locked for 15 minutes",
    )
