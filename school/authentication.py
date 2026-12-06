"""Sign-in by the username typed on this host, not by the global login_id."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.hashers import check_password, make_password

User = get_user_model()

# Hashed once so an unknown username takes about as long as a wrong password.
_DUMMY_HASH = make_password("not-a-real-password")


def plain_username(value, school):
    """Accept either the short username or the stored login_id."""
    value = (value or "").strip()
    if school is None:
        prefix = "platform:"
    else:
        prefix = f"{school.slug}:"
    if value.startswith(prefix):
        return value[len(prefix) :]
    return value


def axes_username(request, credentials):
    """Lock key includes the school, so one school's failures never lock another."""
    typed = credentials.get("username") or credentials.get("login_id") or ""
    school = getattr(request, "school", None)
    name = plain_username(typed, school)
    if school is not None:
        return f"{school.slug}:{name}"
    # Hosted apex may type "sunrise:A184220".
    if ":" in (typed or "") and getattr(settings, "PLATFORM_HOSTED", False):
        return typed.strip()
    return f"platform:{name}"


class SchoolBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        if request is None or password is None:
            return None
        school = getattr(request, "school", None)
        on_platform = getattr(request, "is_platform_host", False)
        if school is None and not on_platform:
            return None
        typed = username if username is not None else kwargs.get("login_id")
        typed = (typed or "").strip()
        # Cursor hosted single host: allow "sunrise:A184220" on the apex login form.
        if (
            school is None
            and on_platform
            and getattr(settings, "PLATFORM_HOSTED", False)
            and ":" in typed
            and not typed.startswith("platform:")
        ):
            slug, name = typed.split(":", 1)
            slug, name = slug.strip(), name.strip()
            if slug and name:
                user = User.objects.filter(school__slug=slug, username=name).first()
                if user is None:
                    check_password(password, _DUMMY_HASH)
                    return None
                if not user.check_password(password):
                    return None
                if not self.user_can_authenticate(user):
                    return None
                return user
        name = plain_username(typed, school)
        if not name:
            return None
        if school is None:
            user = User.objects.filter(school__isnull=True, username=name).first()
        else:
            user = User.objects.filter(school=school, username=name).first()
        if user is None:
            check_password(password, _DUMMY_HASH)
            return None
        if not user.check_password(password):
            return None
        if not self.user_can_authenticate(user):
            return None
        return user
