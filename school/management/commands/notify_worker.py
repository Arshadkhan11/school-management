"""Process the notification outbox. Run as a Compose service (loop + sleep)."""

from __future__ import annotations

import logging
import time

from django.core.management.base import BaseCommand
from django.db import connection

from school.notify import enqueue_attendance_reminders, queue_depth
from school.notify_worker import process_batch, supports_skip_locked
from workflow.services import publish_due_items

logger = logging.getLogger("karobapaar.notify")

RELEASE_CHECK_SECONDS = 60


class Command(BaseCommand):
    help = "Claim pending notification deliveries and send them (SKIP LOCKED on Postgres)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--once",
            action="store_true",
            help="Process one batch and exit (useful in tests).",
        )
        parser.add_argument(
            "--sleep",
            type=float,
            default=5.0,
            help="Seconds to sleep between batches when looping (default 5).",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=20,
            help="Max deliveries to claim per batch (default 20).",
        )
        parser.add_argument(
            "--skip-reminders",
            action="store_true",
            help="Do not enqueue attendance cutoff reminders each cycle.",
        )

    def handle(self, *args, **options):
        if not supports_skip_locked():
            self.stderr.write(
                self.style.WARNING(
                    f"SKIP LOCKED needs Postgres; vendor={connection.vendor}. "
                    "Worker still runs but concurrent workers are unsafe."
                )
            )
        once = bool(options["once"])
        sleep_s = max(0.5, float(options["sleep"]))
        batch_size = max(1, int(options["batch_size"]))
        skip_reminders = bool(options["skip_reminders"])

        last_release = None
        while True:
            # Report cards and marks approved with a release time go out once it passes.
            if last_release is None or time.monotonic() - last_release >= RELEASE_CHECK_SECONDS:
                last_release = time.monotonic()
                try:
                    released = publish_due_items()
                    if released:
                        logger.info("due_items_published count=%s", len(released))
                except Exception:  # noqa: BLE001
                    logger.exception("publish_due_items_failed")
            if not skip_reminders:
                try:
                    n = enqueue_attendance_reminders()
                    if n:
                        logger.info("attendance_reminders_enqueued count=%s", n)
                except Exception:  # noqa: BLE001
                    logger.exception("attendance_reminders_failed")
            try:
                counts = process_batch(limit=batch_size)
                depth = queue_depth()
                logger.info(
                    "notify_worker_tick claimed=%s sent=%s failed=%s skipped=%s "
                    "retry_pending=%s queue_pending=%s queue_failed=%s",
                    counts["claimed"],
                    counts["sent"],
                    counts["failed"],
                    counts["skipped"],
                    counts["pending"],
                    depth["pending"],
                    depth["failed"],
                )
            except Exception:  # noqa: BLE001
                logger.exception("notify_worker_batch_failed")
            if once:
                return
            time.sleep(sleep_s)
