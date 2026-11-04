from django.core.management.base import BaseCommand

from workflow.services import publish_due_items


class Command(BaseCommand):
    help = (
        "Publish approved marks and report cards whose release time has passed. "
        "Do not schedule this. Scheduling is Phase 7."
    )

    def handle(self, *args, **options):
        published = publish_due_items()
        count = len(published)
        if count == 0:
            self.stdout.write("No items were due.")
            return
        for item in published:
            self.stdout.write(f"Published: {item.title}")
        self.stdout.write(self.style.SUCCESS(f"Published {count} item(s)."))
