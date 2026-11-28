"""Purge child/school personal data after the hold window (and checklist sign-off)."""

from django.core.management.base import BaseCommand
from django.utils import timezone

from school.data_rights import DataRightsError, purge_child_personal_data, purge_school_personal_data
from school.models import ChildDeletionHold, SchoolDeletionHold, User
from school.tenancy import tenant_context


class Command(BaseCommand):
    help = "Purge personal fields for deletion holds whose window has ended."

    def add_arguments(self, parser):
        parser.add_argument(
            "--actor-username",
            default="",
            help="Platform username recorded on the audit (required).",
        )
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        username = (options.get("actor_username") or "").strip()
        actor = User.objects.filter(username=username, school__isnull=True).first()
        if actor is None or not actor.is_platform_user:
            self.stderr.write("Pass --actor-username for a platform staff account.")
            return
        now = timezone.now()
        child_holds = ChildDeletionHold.unscoped.filter(
            status=ChildDeletionHold.Status.HOLD, hold_until__lte=now
        )
        school_holds = SchoolDeletionHold.unscoped.filter(
            status=SchoolDeletionHold.Status.HOLD, hold_until__lte=now
        )
        if options["dry_run"]:
            self.stdout.write(f"Would purge {child_holds.count()} child holds, {school_holds.count()} school holds.")
            return
        for hold in child_holds:
            with tenant_context(hold.school):
                try:
                    purge_child_personal_data(actor=actor, hold=hold)
                    self.stdout.write(f"Purged child hold {hold.pk}")
                except DataRightsError as exc:
                    self.stderr.write(f"Skip child hold {hold.pk}: {exc.message}")
        for hold in school_holds:
            with tenant_context(hold.school):
                try:
                    purge_school_personal_data(actor=actor, hold=hold)
                    self.stdout.write(f"Purged school hold {hold.pk}")
                except DataRightsError as exc:
                    self.stderr.write(f"Skip school hold {hold.pk}: {exc.message}")
