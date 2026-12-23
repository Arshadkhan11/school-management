"""Phase 8a notifications: outbox enqueue + preferences + recipient resolution.

Domain actions call ``enqueue_*`` inside the same ``transaction.atomic`` block that
commits the business change. Rows are written immediately (not only on_commit).
A separate worker claims ``NotificationDelivery`` rows and sends them.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta

from django.conf import settings
from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone

from .calendar import school_settings
from .models import (
    Notification,
    NotificationDelivery,
    NotificationEmailCapCounter,
    NotificationPreference,
    NotifyOpsCounter,
    ParentLink,
    School,
    Section,
    Student,
    Teacher,
    User,
)

logger = logging.getLogger("karobapaar.notify")

# Defaults (also listed in the Phase 8a report).
QUIET_START = time(21, 0)  # 21:00 IST
QUIET_END = time(7, 0)  # 07:00 IST
MAX_DELIVERY_ATTEMPTS = 5
ANNOUNCEMENT_BATCH_SIZE = 100
UNSUBSCRIBE_SALT = "notify-unsubscribe-v1"
UNSUBSCRIBE_MAX_AGE = 60 * 60 * 24 * 30  # 30 days

# Channels enabled by default per event. absence_marked cannot be disabled.
DEFAULT_CHANNELS = {
    Notification.EventType.ABSENCE_MARKED: {
        NotificationDelivery.Channel.IN_APP,
        NotificationDelivery.Channel.EMAIL,
    },
    Notification.EventType.LEAVE_DECIDED: {
        NotificationDelivery.Channel.IN_APP,
        NotificationDelivery.Channel.EMAIL,
    },
    Notification.EventType.ANNOUNCEMENT_NEW: {NotificationDelivery.Channel.IN_APP},
    Notification.EventType.REPORT_CARD_RELEASED: {
        NotificationDelivery.Channel.IN_APP,
        NotificationDelivery.Channel.EMAIL,
    },
    Notification.EventType.ATTENDANCE_REMINDER: {
        NotificationDelivery.Channel.IN_APP,
        NotificationDelivery.Channel.EMAIL,
    },
    Notification.EventType.PASSWORD_RESET_ADMIN: {NotificationDelivery.Channel.IN_APP},
    Notification.EventType.COVER_LESSON: {
        NotificationDelivery.Channel.IN_APP,
        NotificationDelivery.Channel.EMAIL,
    },
}

# Email during quiet hours is deferred unless the event is urgent.
URGENT_EMAIL_EVENTS = frozenset(
    {
        Notification.EventType.ABSENCE_MARKED,
        Notification.EventType.PASSWORD_RESET_ADMIN,
    }
)

# Parents/teachers may toggle these; absence_marked is locked on.
TOGGLEABLE_EVENTS = frozenset(
    {
        Notification.EventType.LEAVE_DECIDED,
        Notification.EventType.ANNOUNCEMENT_NEW,
        Notification.EventType.REPORT_CARD_RELEASED,
        Notification.EventType.ATTENDANCE_REMINDER,
        Notification.EventType.COVER_LESSON,
    }
)


def first_name(full_name: str) -> str:
    return (full_name or "").strip().split()[0] if (full_name or "").strip() else "there"


def school_may_notify(school) -> bool:
    """Read-only / blocked schools do not enqueue (billing stays platform-level)."""
    return school.access_state() == School.Access.FULL


def in_quiet_hours(when=None) -> bool:
    when = timezone.localtime(when or timezone.now())
    t = when.time()
    return t >= QUIET_START or t < QUIET_END


def next_quiet_end(when=None):
    """Next 07:00 Asia/Kolkata at or after ``when``."""
    when = timezone.localtime(when or timezone.now())
    morning = when.replace(hour=7, minute=0, second=0, microsecond=0)
    if when.time() < QUIET_END:
        return morning
    if when.time() >= QUIET_START:
        return morning + timedelta(days=1)
    return when


def channel_enabled(user, event_type, channel) -> bool:
    if event_type == Notification.EventType.ABSENCE_MARKED:
        return True
    default_on = channel in DEFAULT_CHANNELS.get(event_type, set())
    pref = NotificationPreference.objects.filter(
        school_id=user.school_id,
        user=user,
        event_type=event_type,
        channel=channel,
    ).first()
    if pref is None:
        return default_on
    return bool(pref.enabled)


def set_preference(user, event_type, channel, enabled):
    if event_type == Notification.EventType.ABSENCE_MARKED and not enabled:
        raise ValueError("Absence alerts cannot be turned off.")
    if event_type not in TOGGLEABLE_EVENTS and event_type != Notification.EventType.ABSENCE_MARKED:
        # password_reset_admin is admin-only; ignore toggles from parents/teachers
        if user.role not in (User.Role.ADMIN, User.Role.COORDINATOR):
            raise ValueError("That alert cannot be changed.")
    pref, _ = NotificationPreference.objects.update_or_create(
        school=user.school,
        user=user,
        event_type=event_type,
        channel=channel,
        defaults={"enabled": bool(enabled)},
    )
    return pref


def parents_for_student(student):
    return list(
        User.objects.filter(
            school_id=student.school_id,
            role=User.Role.PARENT,
            is_active=True,
            archived_at__isnull=True,
            child_links__student=student,
        ).distinct()
    )


def unsubscribe_token(user, event_type) -> str:
    return signing.dumps(
        {"u": user.pk, "e": event_type, "s": user.school_id},
        salt=UNSUBSCRIBE_SALT,
    )


def parse_unsubscribe_token(token):
    data = signing.loads(token, salt=UNSUBSCRIBE_SALT, max_age=UNSUBSCRIBE_MAX_AGE)
    user = User.objects.get(pk=data["u"], school_id=data["s"])
    event_type = data["e"]
    if event_type not in Notification.EventType.values:
        raise signing.BadSignature("bad event")
    if event_type == Notification.EventType.ABSENCE_MARKED:
        raise signing.BadSignature("absence locked")
    return user, event_type


HOOK_FAILURE_COUNTER = "notify_hook_failures"


def _cap_row(school, day, scope: str):
    """Lock or create the shared cap counter row (DB, not LocMem)."""
    row = (
        NotificationEmailCapCounter.objects.select_for_update()
        .filter(school=school, day=day, scope=scope)
        .first()
    )
    if row is not None:
        return row
    try:
        with transaction.atomic():
            return NotificationEmailCapCounter.objects.create(
                school=school, day=day, scope=scope, count=0
            )
    except IntegrityError:
        return (
            NotificationEmailCapCounter.objects.select_for_update()
            .filter(school=school, day=day, scope=scope)
            .get()
        )


def reserve_email_cap(school, user) -> bool:
    """Atomically check+bump school and per-user daily email caps in Postgres.

    Shared across processes/workers (database counters, not per-process LocMem).
    """
    settings_row = school_settings(school)
    school_cap = settings_row.notify_email_daily_cap or 2000
    user_cap = settings_row.notify_email_per_user_daily_cap or 50
    day = timezone.localdate()
    with transaction.atomic():
        school_row = _cap_row(school, day, "school")
        user_row = _cap_row(school, day, f"user:{user.pk}")
        if school_row.count >= school_cap or user_row.count >= user_cap:
            return False
        NotificationEmailCapCounter.objects.filter(pk=school_row.pk).update(count=F("count") + 1)
        NotificationEmailCapCounter.objects.filter(pk=user_row.pk).update(count=F("count") + 1)
        return True


def email_cap_count(school, *, user=None, day=None) -> int:
    day = day or timezone.localdate()
    scope = "school" if user is None else f"user:{user.pk}"
    row = NotificationEmailCapCounter.objects.filter(
        school=school, day=day, scope=scope
    ).first()
    return int(row.count) if row else 0


def record_notify_hook_failure(hook_name: str, exc: Exception) -> None:
    """Log (no PII) and increment the shared hook-failure counter."""
    err = exc.__class__.__name__
    logger.warning(
        "notify_hook_failed hook=%s error=%s",
        hook_name,
        err,
    )
    try:
        with transaction.atomic():
            row = (
                NotifyOpsCounter.objects.select_for_update()
                .filter(name=HOOK_FAILURE_COUNTER)
                .first()
            )
            if row is None:
                try:
                    row = NotifyOpsCounter.objects.create(
                        name=HOOK_FAILURE_COUNTER, value=0
                    )
                except IntegrityError:
                    row = (
                        NotifyOpsCounter.objects.select_for_update()
                        .filter(name=HOOK_FAILURE_COUNTER)
                        .get()
                    )
            NotifyOpsCounter.objects.filter(pk=row.pk).update(value=F("value") + 1)
    except Exception:  # noqa: BLE001 — never raise from failure accounting
        logger.exception("notify_hook_failure_counter_update_failed")


def notify_hook_failure_count() -> int:
    row = NotifyOpsCounter.objects.filter(name=HOOK_FAILURE_COUNTER).first()
    return int(row.value) if row else 0


def run_notify_hook(hook_name: str, fn):
    """Run ``fn`` in a nested atomic (savepoint) so DB errors cannot abort the outer txn.

    On Postgres, an unhandled error inside the outer transaction marks it aborted.
    A nested ``atomic()`` rolls back only the savepoint; the surrounding domain
    action can still commit. Failures are logged (class name only) and counted.
    """
    try:
        with transaction.atomic():
            return fn()
    except Exception as exc:  # noqa: BLE001
        record_notify_hook_failure(hook_name, exc)
        return None


def enqueue_notification(
    *,
    school,
    recipient,
    event_type,
    title,
    body,
    link="",
    idempotency_key,
    source_type="",
    source_id=None,
    channels=None,
):
    """Create Notification + Delivery rows in the current transaction.

    Safe to call multiple times with the same idempotency_key — duplicates are ignored.
    Returns the notification (existing or new) or None if skipped (read-only school, etc.).
    """
    if not school_may_notify(school):
        return None
    if recipient.school_id != school.pk:
        return None
    if not recipient.is_active or recipient.archived_at is not None:
        return None

    title = " ".join((title or "").split())[:200]
    body = (body or "").replace("\r\n", "\n").strip()
    if not title or not body:
        return None

    wanted = set(channels) if channels is not None else set(DEFAULT_CHANNELS.get(event_type, ()))
    if not wanted:
        return None

    try:
        with transaction.atomic():
            notification, created = Notification.objects.get_or_create(
                school=school,
                recipient=recipient,
                idempotency_key=idempotency_key[:191],
                defaults={
                    "event_type": event_type,
                    "title": title,
                    "body": body,
                    "link": (link or "")[:500],
                    "source_type": (source_type or "")[:100],
                    "source_id": source_id,
                },
            )
            if not created:
                return notification

            now = timezone.now()
            for channel in wanted:
                if not channel_enabled(recipient, event_type, channel):
                    continue
                # Optional WhatsApp channel: skip unless parent consented for this child.
                if channel == NotificationDelivery.Channel.WHATSAPP:
                    from school.models import ConsentPurpose, Student
                    from school.privacy import parent_allows_purpose

                    child = None
                    if source_type == "student" and source_id:
                        child = Student.objects.filter(school=school, pk=source_id).first()
                    if child is None or not parent_allows_purpose(
                        recipient, child, ConsentPurpose.WHATSAPP_UPDATES
                    ):
                        continue
                delivery_key = f"{idempotency_key[:180]}:{channel}"
                status = NotificationDelivery.Status.PENDING
                next_at = now
                last_error = ""
                if channel == NotificationDelivery.Channel.EMAIL:
                    if not (recipient.email or "").strip():
                        status = NotificationDelivery.Status.SKIPPED
                        last_error = "no_email"
                    elif not reserve_email_cap(school, recipient):
                        status = NotificationDelivery.Status.SKIPPED
                        last_error = "rate_limited"
                    elif event_type not in URGENT_EMAIL_EVENTS and in_quiet_hours(now):
                        next_at = next_quiet_end(now)
                # In-app is "sent" when the notification row exists; still track delivery.
                if channel == NotificationDelivery.Channel.IN_APP:
                    status = NotificationDelivery.Status.SENT
                try:
                    NotificationDelivery.objects.create(
                        school=school,
                        notification=notification,
                        channel=channel,
                        status=status,
                        next_attempt_at=next_at if status == NotificationDelivery.Status.PENDING else None,
                        last_error=last_error[:200],
                        idempotency_key=delivery_key[:220],
                        sent_at=now if status == NotificationDelivery.Status.SENT else None,
                    )
                except IntegrityError:
                    continue
            return notification
    except IntegrityError:
        return Notification.objects.filter(
            school=school, recipient=recipient, idempotency_key=idempotency_key[:191]
        ).first()


# --- Domain event helpers -------------------------------------------------------


def notify_absence_marked(*, school, work_item, student):
    """Parents of an absent student — after attendance goes live."""
    for parent in parents_for_student(student):
        child = first_name(student.full_name)
        day = work_item.day.isoformat() if work_item.day else ""
        enqueue_notification(
            school=school,
            recipient=parent,
            event_type=Notification.EventType.ABSENCE_MARKED,
            title=f"{child} was marked absent",
            body=f"{child} was marked absent on {day}. Sign in to view attendance.",
            link=reverse("attendance"),
            idempotency_key=f"absence:{work_item.pk}:{student.pk}:{parent.pk}",
            source_type="workflow.WorkItem",
            source_id=work_item.pk,
        )


def notify_leave_decided(*, leave):
    recipient = leave.submitted_by
    if recipient is None:
        return
    who = leave.student.full_name if leave.student_id else "Your leave"
    child = first_name(who) if leave.student_id else "Your"
    status = leave.get_status_display().lower()
    enqueue_notification(
        school=leave.school,
        recipient=recipient,
        event_type=Notification.EventType.LEAVE_DECIDED,
        title=f"Leave {status}",
        body=(
            f"{child}'s leave ({leave.from_date}–{leave.to_date}) was {status}."
            if leave.student_id
            else f"Your leave ({leave.from_date}–{leave.to_date}) was {status}."
        ),
        link=reverse("leave_detail", args=[leave.pk]),
        idempotency_key=f"leave:{leave.pk}:{leave.status}:{recipient.pk}",
        source_type="school.LeaveRequest",
        source_id=leave.pk,
    )


def _notify_cover(booking, *, key, title, body):
    enqueue_notification(
        school=booking.school,
        recipient=booking.substitute.user,
        event_type=Notification.EventType.COVER_LESSON,
        title=title,
        body=body,
        link=reverse("timetable_mine"),
        idempotency_key=f"cover:{booking.pk}:{key}",
        source_type="school.Substitution",
        source_id=booking.pk,
    )


def _cover_when(booking):
    period = booking.period
    return (
        f"{booking.day:%A} {booking.day.day} {booking.day:%B}, {period.name} "
        f"({period.start_time:%H:%M}–{period.end_time:%H:%M})"
    )


def notify_cover_assigned(*, booking):
    """Tell the substitute. The reason for the other teacher's leave is never included."""
    _notify_cover(
        booking,
        key="assigned",
        title=f"Please cover {booking.section.label}",
        body=(
            f"{_cover_when(booking)}: {booking.subject.name} for {booking.section.label}, "
            f"in place of {booking.absent_teacher.user.full_name}."
        ),
    )


def notify_cover_cancelled(*, booking):
    _notify_cover(
        booking,
        key="cancelled",
        title=f"{booking.section.label} no longer needs you",
        body=f"You do not need to cover {booking.section.label} on {_cover_when(booking)}.",
    )


def notify_announcement(*, announcement, recipients):
    """Fan-out in batches. Callers pass the recipient queryset/list."""
    school = announcement.school
    title = announcement.title[:200]
    body = f"New announcement: {title}"
    link = reverse("announcement_detail", args=[announcement.pk])
    batch = []
    for user in recipients:
        batch.append(user)
        if len(batch) >= ANNOUNCEMENT_BATCH_SIZE:
            _announce_batch(school, announcement, batch, title, body, link)
            batch = []
    if batch:
        _announce_batch(school, announcement, batch, title, body, link)


def _announce_batch(school, announcement, users, title, body, link):
    for user in users:
        enqueue_notification(
            school=school,
            recipient=user,
            event_type=Notification.EventType.ANNOUNCEMENT_NEW,
            title=title,
            body=body,
            link=link,
            idempotency_key=f"announcement:{announcement.pk}:{user.pk}",
            source_type="school.Announcement",
            source_id=announcement.pk,
        )


def announcement_recipients(announcement):
    """Parents and teachers addressed by the announcement (active only)."""
    school = announcement.school
    qs = User.objects.filter(
        school=school,
        is_active=True,
        archived_at__isnull=True,
        role__in=(User.Role.PARENT, User.Role.TEACHER, User.Role.MANAGEMENT),
    )
    if announcement.audience == announcement.Audience.SCHOOL:
        return list(qs)
    section_ids = list(announcement.targets.values_list("section_id", flat=True))
    parent_ids = ParentLink.objects.filter(
        school=school, student__section_id__in=section_ids
    ).values_list("parent_id", flat=True)
    teacher_ids = Teacher.objects.filter(
        school=school,
        class_sections__pk__in=section_ids,
        archived_at__isnull=True,
    ).values_list("user_id", flat=True)
    # Also class teachers via Section.class_teacher
    class_teacher_ids = Section.objects.filter(
        school=school, pk__in=section_ids, class_teacher__isnull=False
    ).values_list("class_teacher__user_id", flat=True)
    return list(qs.filter(Q(pk__in=parent_ids) | Q(pk__in=teacher_ids) | Q(pk__in=class_teacher_ids)))


def notify_report_card_released(*, work_item, student):
    for parent in parents_for_student(student):
        child = first_name(student.full_name)
        enqueue_notification(
            school=work_item.school,
            recipient=parent,
            event_type=Notification.EventType.REPORT_CARD_RELEASED,
            title=f"{child}'s report card is ready",
            body=f"{child}'s report card has been released. Sign in to view it.",
            link=reverse("marks_parent"),
            idempotency_key=f"reportcard:{work_item.pk}:{parent.pk}",
            source_type="workflow.WorkItem",
            source_id=work_item.pk,
        )


def notify_password_reset_admin(*, school, admin_user, target_user):
    """Notice to the admin who reset a password (not to the end user)."""
    enqueue_notification(
        school=school,
        recipient=admin_user,
        event_type=Notification.EventType.PASSWORD_RESET_ADMIN,
        title="Password reset completed",
        body=f"You reset the password for {target_user.username}.",
        link=reverse("school_users"),
        idempotency_key=(
            f"pwreset:{admin_user.pk}:{target_user.pk}:{timezone.localdate().isoformat()}"
        ),
        source_type="school.User",
        source_id=target_user.pk,
    )


def notify_attendance_reminder(*, school, teacher_user, section, day):
    enqueue_notification(
        school=school,
        recipient=teacher_user,
        event_type=Notification.EventType.ATTENDANCE_REMINDER,
        title=f"Attendance not submitted for {section.label}",
        body=f"Please submit attendance for {section.label} on {day.isoformat()}.",
        link=reverse("attendance_section", args=[section.pk]),
        idempotency_key=f"attremind:{section.pk}:{day.isoformat()}:{teacher_user.pk}",
        source_type="school.Section",
        source_id=section.pk,
    )


def on_attendance_published(item):
    """Enqueue absence alerts for every Absent mark on a newly live register."""
    from .models import AttendanceMark

    marks = (
        AttendanceMark.objects.filter(work_item=item, status=AttendanceMark.Status.ABSENT)
        .select_related("student")
        .order_by("pk")
    )
    for mark in marks:
        notify_absence_marked(school=item.school, work_item=item, student=mark.student)


def on_report_card_published(item):
    card = getattr(item, "report_card", None)
    if card is None:
        return
    notify_report_card_released(work_item=item, student=card.student)


def enqueue_attendance_reminders(now=None):
    """After the school's attendance cutoff, remind class teachers with no live register."""
    from workflow.models import WorkItem

    from .calendar import school_settings as get_settings
    from .tenancy import tenant_context

    now = timezone.localtime(now or timezone.now())
    today = now.date()
    enqueued = 0
    for school in School.objects.order_by("pk"):
        if not school_may_notify(school):
            continue
        with tenant_context(school):
            settings_row = get_settings(school)
            cutoff = settings_row.attendance_edit_cutoff
            if now.time() < cutoff:
                continue
            sections = (
                Section.objects.filter(school=school, archived_at__isnull=True)
                .select_related("class_teacher__user")
                .order_by("pk")
            )
            for section in sections:
                teacher = section.class_teacher
                if teacher is None or teacher.archived_at is not None:
                    continue
                teacher_user = teacher.user
                if not teacher_user.is_active or teacher_user.archived_at is not None:
                    continue
                has_live = WorkItem.objects.filter(
                    school=school,
                    kind=WorkItem.Kind.ATTENDANCE,
                    section=section,
                    day=today,
                    state=WorkItem.State.PUBLISHED,
                    superseded_at__isnull=True,
                ).exists()
                if has_live:
                    continue
                before = Notification.objects.filter(
                    school=school,
                    recipient=teacher_user,
                    idempotency_key=f"attremind:{section.pk}:{today.isoformat()}:{teacher_user.pk}",
                ).exists()
                notify_attendance_reminder(
                    school=school,
                    teacher_user=teacher_user,
                    section=section,
                    day=today,
                )
                if not before:
                    enqueued += 1
    return enqueued


def unread_count(user) -> int:
    if not user.is_authenticated or user.school_id is None:
        return 0
    return Notification.objects.filter(
        school_id=user.school_id, recipient=user, read_at__isnull=True
    ).count()


def mark_read(user, notification):
    if notification.recipient_id != user.pk:
        return notification
    if notification.read_at is None:
        notification.read_at = timezone.now()
        notification.save(update_fields=["read_at"])
    return notification


def mark_all_read(user):
    Notification.objects.filter(
        school_id=user.school_id, recipient=user, read_at__isnull=True
    ).update(read_at=timezone.now())


def queue_depth(*, school=None):
    """Queue depth + hook failures for ops metrics.

    Pass ``school`` to count only that school's deliveries (school admin view).
    Omit it for platform-wide depth (platform staff only).
    """
    if school is None:
        pending_qs = NotificationDelivery.unscoped.filter(
            status=NotificationDelivery.Status.PENDING
        )
        failed_qs = NotificationDelivery.unscoped.filter(
            status=NotificationDelivery.Status.FAILED
        )
    else:
        pending_qs = NotificationDelivery.unscoped.filter(
            school_id=school.pk, status=NotificationDelivery.Status.PENDING
        )
        failed_qs = NotificationDelivery.unscoped.filter(
            school_id=school.pk, status=NotificationDelivery.Status.FAILED
        )
    return {
        "pending": pending_qs.count(),
        "failed": failed_qs.count(),
        "hook_failures": notify_hook_failure_count(),
    }
