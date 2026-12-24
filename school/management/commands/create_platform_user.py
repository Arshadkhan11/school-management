"""Create a control-panel login (admin.<domain>) from the server's command line.

Django's own ``createsuperuser`` cannot be used: people here sign in with a username
that is only unique inside a school, and every login needs a role.
"""

import getpass
import sys

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from karobapaar.platform.models import PlatformAuditEvent
from school.models import SecurityEvent, User
from school.signals import write_security_event

PASSWORD_TRIES = 3


class Command(BaseCommand):
    help = "Create a control-panel login. Asks for the password; it is never shown or logged."

    def add_arguments(self, parser):
        parser.add_argument("--username", help="Sign-in name, for example: super")
        parser.add_argument("--name", help="The person's full name")
        parser.add_argument("--email", default="", help="Optional")
        parser.add_argument(
            "--role",
            choices=[str(role) for role in User.PLATFORM_ROLES],
            default=str(User.Role.PLATFORM_SUPERUSER),
            help="platform_superuser (default) can do everything. platform_support cannot record payments.",
        )

    def handle(self, *args, **options):
        # Without a real terminal, getpass falls back to showing what is typed.
        if not sys.stdin.isatty():
            raise CommandError("Run this in a terminal, so the password can be typed without being shown.")
        try:
            user = self._new_user(options)
            user.set_password(self._ask_password(user))
        except (KeyboardInterrupt, EOFError):
            raise CommandError("Cancelled. Nothing was created.")
        self._save(user)
        self.stdout.write(
            self.style.SUCCESS(f"Created {user.username} ({user.get_role_display()}). Sign in on the admin address.")
        )

    def _new_user(self, options):
        username = (options["username"] or input("Username: ")).strip()
        if User.objects.filter(school__isnull=True, username__iexact=username).exists():
            raise CommandError(f"A control-panel login named {username} already exists.")
        full_name = " ".join((options["name"] or input("Full name: ")).split())
        if len(full_name) < 2:
            raise CommandError("Enter the person's name.")
        user = User(
            username=username,
            full_name=full_name,
            email=options["email"].strip().lower(),
            role=options["role"],
            school=None,
            is_staff=True,
        )
        try:
            user.full_clean(exclude=["password", "login_id"])
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages))
        return user

    def _ask_password(self, user):
        for _ in range(PASSWORD_TRIES):
            password = getpass.getpass("Password (nothing appears as you type): ")
            if password != getpass.getpass("Password again: "):
                self.stderr.write("The two passwords do not match.")
                continue
            try:
                validate_password(password, user=user)
            except ValidationError as exc:
                self.stderr.write("\n".join(exc.messages))
                continue
            return password
        raise CommandError("No password was accepted. Nothing was created.")

    @transaction.atomic
    def _save(self, user):
        user.save()
        # Nobody is signed in here, so there is no actor. The source says where it came from.
        write_security_event(
            school=None,
            action=SecurityEvent.Action.USER_CREATED,
            username=user.username,
            note=f"{user.role}, from the server command line",
        )
        PlatformAuditEvent.objects.create(
            actor=None,
            action="platform_user_created",
            source=PlatformAuditEvent.Source.SERVER,
            payload={"username": user.username, "role": user.role},
        )
