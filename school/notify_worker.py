"""Claim and send pending NotificationDelivery rows (SKIP LOCKED on Postgres)."""

from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from .models import Notification, NotificationDelivery
from .notify import MAX_DELIVERY_ATTEMPTS, unsubscribe_token
from .notify_providers import get_email_provider

logger = logging.getLogger("karobapaar.notify")


def _backoff_seconds(attempts: int) -> int:
    return min(6 * 3600, 60 * (5 ** max(0, attempts - 1)))


def claim_pending(limit=20):
    """Lock and return pending deliveries ready to send (cross-tenant via unscoped)."""
    now = timezone.now()
    ready = Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now)
    with transaction.atomic():
        qs = (
            NotificationDelivery.unscoped.select_for_update(skip_locked=True)
            .filter(status=NotificationDelivery.Status.PENDING)
            .filter(ready)
            .select_related("notification", "notification__recipient", "school")
            .order_by("next_attempt_at", "pk")[:limit]
        )
        rows = list(qs)
        if not rows:
            return []
        ids = [r.pk for r in rows]
        NotificationDelivery.unscoped.filter(pk__in=ids).update(attempts=F("attempts") + 1)
        return list(
            NotificationDelivery.unscoped.select_related(
                "notification", "notification__recipient", "school"
            ).filter(pk__in=ids)
        )


def process_one(delivery: NotificationDelivery) -> str:
    """Send one delivery. Returns new status string."""
    if delivery.channel == NotificationDelivery.Channel.IN_APP:
        delivery.status = NotificationDelivery.Status.SENT
        delivery.sent_at = timezone.now()
        delivery.last_error = ""
        delivery.save(update_fields=["status", "sent_at", "last_error", "attempts"])
        return delivery.status

    if delivery.channel != NotificationDelivery.Channel.EMAIL:
        # Extension point: WhatsApp / push providers plug in here.
        delivery.status = NotificationDelivery.Status.SKIPPED
        delivery.last_error = "channel_not_implemented"
        delivery.save(update_fields=["status", "last_error", "attempts"])
        return delivery.status

    notification = delivery.notification
    recipient = notification.recipient
    email = (recipient.email or "").strip()
    if not email:
        delivery.status = NotificationDelivery.Status.SKIPPED
        delivery.last_error = "no_email"
        delivery.save(update_fields=["status", "last_error", "attempts"])
        return delivery.status

    unsub = ""
    if notification.event_type != Notification.EventType.ABSENCE_MARKED:
        try:
            from django.urls import reverse

            token = unsubscribe_token(recipient, notification.event_type)
            path = reverse("notify_unsubscribe", args=[token])
            base = getattr(settings, "NOTIFY_PUBLIC_BASE_URL", "") or ""
            unsub = f"\n\nUnsubscribe: {base}{path}" if base else f"\n\nUnsubscribe path: {path}"
        except Exception:  # noqa: BLE001
            unsub = ""

    body = f"{notification.body}{unsub}\n"
    provider = get_email_provider()
    result = provider.send(
        to_email=email,
        subject=notification.title,
        body=body,
        school_slug=delivery.school.slug,
    )
    if result.ok:
        delivery.status = NotificationDelivery.Status.SENT
        delivery.sent_at = timezone.now()
        delivery.provider_message_id = (result.provider_message_id or "")[:120]
        delivery.last_error = ""
        delivery.next_attempt_at = None
        delivery.save(
            update_fields=[
                "status",
                "sent_at",
                "provider_message_id",
                "last_error",
                "next_attempt_at",
                "attempts",
            ]
        )
        logger.info(
            "delivery_sent id=%s channel=email attempts=%s",
            delivery.pk,
            delivery.attempts,
        )
        return delivery.status

    attempts = delivery.attempts
    if attempts >= MAX_DELIVERY_ATTEMPTS:
        delivery.status = NotificationDelivery.Status.FAILED
        delivery.last_error = (result.error or "send_failed")[:200]
        delivery.next_attempt_at = None
        delivery.save(update_fields=["status", "last_error", "next_attempt_at", "attempts"])
        logger.warning("delivery_failed id=%s error=%s", delivery.pk, delivery.last_error)
        return delivery.status

    delay = _backoff_seconds(attempts)
    delivery.status = NotificationDelivery.Status.PENDING
    delivery.last_error = (result.error or "send_failed")[:200]
    delivery.next_attempt_at = timezone.now() + timedelta(seconds=delay)
    delivery.save(update_fields=["status", "last_error", "next_attempt_at", "attempts"])
    logger.info(
        "delivery_retry id=%s attempts=%s next_in=%ss",
        delivery.pk,
        attempts,
        delay,
    )
    return delivery.status


def process_batch(limit=20) -> dict:
    claimed = claim_pending(limit=limit)
    counts = {"claimed": len(claimed), "sent": 0, "failed": 0, "skipped": 0, "pending": 0}
    for delivery in claimed:
        status = process_one(delivery)
        if status == NotificationDelivery.Status.SENT:
            counts["sent"] += 1
        elif status == NotificationDelivery.Status.FAILED:
            counts["failed"] += 1
        elif status == NotificationDelivery.Status.SKIPPED:
            counts["skipped"] += 1
        else:
            counts["pending"] += 1
    return counts


def supports_skip_locked() -> bool:
    return connection.vendor == "postgresql"
