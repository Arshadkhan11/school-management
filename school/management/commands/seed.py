from django.core.management.base import BaseCommand

from school.seed import demo_exists, reset_demo, seed_demo


class Command(BaseCommand):
    help = "Load Sunrise Public School, Lakeview Academy, and the tech-team logins."

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Delete existing school data, then load the sample schools again.",
        )

    def handle(self, *args, **options):
        if options["reset"]:
            reset_demo()
            self.stdout.write("Cleared existing school data.")
        elif demo_exists():
            self.stdout.write("Sample schools are already loaded. Use --reset to load them again.")
            return
        for line in seed_demo():
            self.stdout.write(line)
        self.stdout.write(self.style.SUCCESS("Sample schools are ready."))
