import os

from django.core.management.base import BaseCommand, CommandError

from school.seed import assert_seed_allowed, demo_exists, reset_demo, seed_demo


class Command(BaseCommand):
    help = "Load Sunrise Public School, Lakeview Academy, and the tech-team logins."

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Delete existing school data, then load the sample schools again.",
        )
        parser.add_argument(
            "--allow-production",
            action="store_true",
            help="Allow seed when DEBUG is off. Also requires ALLOW_DEMO_SEED=1.",
        )

    def handle(self, *args, **options):
        allow_production = bool(options["allow_production"])
        try:
            assert_seed_allowed(allow_production=allow_production)
        except Exception as exc:
            raise CommandError(str(exc)) from exc
        if options["reset"]:
            reset_demo()
            self.stdout.write("Cleared existing school data.")
        elif demo_exists():
            self.stdout.write("Sample schools are already loaded. Use --reset to load them again.")
            return
        for line in seed_demo(allow_production=allow_production):
            self.stdout.write(line)
        self.stdout.write(self.style.SUCCESS("Sample schools are ready."))
        if not os.environ.get("DJANGO_DEBUG") == "1":
            self.stdout.write(
                self.style.WARNING(
                    "Passwords above were printed once. They are not stored in plain text."
                )
            )
