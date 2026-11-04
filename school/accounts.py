"""Usernames and temporary passwords. The plain password is only returned to the caller."""

import secrets

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError

from .models import User

# Easy to read aloud. No 0, 1, l, or o.
_PASSWORD_ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"
_ROLE_LETTER = {
    User.Role.ADMIN: "A",
    User.Role.COORDINATOR: "C",
    User.Role.MANAGEMENT: "M",
    User.Role.TEACHER: "T",
    User.Role.PARENT: "P",
}


def generate_username(school, role):
    """Role letter plus six random digits. Not sequential. Unique in the school."""
    letter = _ROLE_LETTER.get(role)
    if letter is None:
        raise ValidationError("That role does not get a school username.")
    for _ in range(40):
        digits = "".join(secrets.choice("0123456789") for _ in range(6))
        username = f"{letter}{digits}"
        if not User.objects.filter(school=school, username=username).exists():
            return username
    raise ValidationError("Could not generate a username. Try again.")


def generate_password():
    """Twelve letters or digits, shown in groups of four so it can be read aloud."""
    raw = "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(12))
    return f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}"


def apply_temporary_password(user):
    """Hash a new temporary password and force a change. Returns the plain password once."""
    for _ in range(5):
        password = generate_password()
        try:
            validate_password(password, user=user)
        except ValidationError:
            continue
        user.must_change_password = True
        user.set_password(password)
        return password
    raise ValidationError("Could not generate a password. Try again.")
