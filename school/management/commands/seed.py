from django.core.management.base import BaseCommand

from school.seed import demo_exists, reset_demo, seed_demo


class Command(BaseCommand):
    help = "Load Sample School. --reset deletes all schools, people, and logins in this database first."

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Delete existing school data, then load Sample School again.",
        )

    def handle(self, *args, **options):
        if options["reset"]:
            reset_demo()
            self.stdout.write("Cleared existing school data.")
        elif demo_exists():
            self.stdout.write("Sample School is already loaded. Use --reset to load it again.")
            return
        seed_demo()
        self.stdout.write(self.style.SUCCESS("Sample School is ready."))
