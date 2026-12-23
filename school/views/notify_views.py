"""In-app notification bell, list, preferences, and signed unsubscribe."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from school.access import role_required
from school.models import Notification, NotificationDelivery, User
from school.notify import (
    TOGGLEABLE_EVENTS,
    channel_enabled,
    mark_all_read,
    mark_read,
    parse_unsubscribe_token,
    set_preference,
    unread_count,
)


@role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.TEACHER,
    User.Role.PARENT,
    User.Role.MANAGEMENT,
)
@require_GET
def notification_list(request):
    items = (
        Notification.objects.filter(school=request.user.school, recipient=request.user)
        .order_by("-created_at", "-pk")[:100]
    )
    return render(
        request,
        "school/notifications.html",
        {
            "notifications": items,
            "unread": unread_count(request.user),
        },
    )


@role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.TEACHER,
    User.Role.PARENT,
    User.Role.MANAGEMENT,
)
@require_POST
def notification_mark_read(request, pk):
    notification = get_object_or_404(
        Notification, pk=pk, school=request.user.school, recipient=request.user
    )
    mark_read(request.user, notification)
    if request.headers.get("HX-Request"):
        return render(
            request,
            "school/_notification_row.html",
            {"item": notification, "unread": unread_count(request.user)},
        )
    next_url = notification.link or "notifications"
    if next_url.startswith("/"):
        return redirect(next_url)
    return redirect("notifications")


@role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.TEACHER,
    User.Role.PARENT,
    User.Role.MANAGEMENT,
)
@require_POST
def notification_mark_all_read(request):
    mark_all_read(request.user)
    if request.headers.get("HX-Request"):
        items = (
            Notification.objects.filter(school=request.user.school, recipient=request.user)
            .order_by("-created_at", "-pk")[:100]
        )
        return render(
            request,
            "school/_notification_list.html",
            {"notifications": items, "unread": 0},
        )
    messages.success(request, "All notifications marked as read.")
    return redirect("notifications")


@role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.TEACHER,
    User.Role.PARENT,
    User.Role.MANAGEMENT,
)
@require_GET
def notification_bell(request):
    """HTMX fragment: bell icon + unread count for the topbar."""
    count = unread_count(request.user)
    return render(request, "school/_notification_bell.html", {"unread": count})


@role_required(User.Role.PARENT, User.Role.TEACHER)
@require_http_methods(["GET", "POST"])
def notification_preferences(request):
    events = [
        (Notification.EventType.ABSENCE_MARKED, "Absence marked", False),
        (Notification.EventType.LEAVE_DECIDED, "Leave decided", True),
        (Notification.EventType.ANNOUNCEMENT_NEW, "New announcement", True),
        (Notification.EventType.REPORT_CARD_RELEASED, "Report card released", True),
        (Notification.EventType.ATTENDANCE_REMINDER, "Attendance reminder", True),
        (Notification.EventType.COVER_LESSON, "Lessons to cover", True),
    ]
    # Teachers care about reminders; parents less so — still show toggleable ones.
    if request.user.role == User.Role.PARENT:
        events = [e for e in events if e[0] not in (Notification.EventType.ATTENDANCE_REMINDER, Notification.EventType.COVER_LESSON)]
    if request.user.role == User.Role.TEACHER:
        events = [
            e
            for e in events
            if e[0]
            in (
                Notification.EventType.ANNOUNCEMENT_NEW,
                Notification.EventType.ATTENDANCE_REMINDER,
                Notification.EventType.LEAVE_DECIDED,
                Notification.EventType.COVER_LESSON,
            )
        ]

    if request.method == "POST":
        for event_type, _label, toggleable in events:
            if not toggleable and event_type == Notification.EventType.ABSENCE_MARKED:
                continue
            if event_type not in TOGGLEABLE_EVENTS:
                continue
            for channel in (
                NotificationDelivery.Channel.IN_APP,
                NotificationDelivery.Channel.EMAIL,
            ):
                key = f"{event_type}__{channel}"
                enabled = request.POST.get(key) == "on"
                try:
                    set_preference(request.user, event_type, channel, enabled)
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return redirect("notification_preferences")
        messages.success(request, "Notification preferences saved.")
        return redirect("notification_preferences")

    rows = []
    for event_type, label, toggleable in events:
        rows.append(
            {
                "event_type": event_type,
                "label": label,
                "toggleable": toggleable,
                "in_app": channel_enabled(
                    request.user, event_type, NotificationDelivery.Channel.IN_APP
                ),
                "email": channel_enabled(
                    request.user, event_type, NotificationDelivery.Channel.EMAIL
                ),
            }
        )
    return render(request, "school/notification_preferences.html", {"rows": rows})


@require_GET
def notify_unsubscribe(request, token):
    """Signed one-click unsubscribe (email channel only). No login required."""
    try:
        user, event_type = parse_unsubscribe_token(token)
    except (signing.BadSignature, signing.SignatureExpired, User.DoesNotExist, KeyError):
        return render(
            request,
            "school/notify_unsubscribe.html",
            {"ok": False, "error": "This unsubscribe link is invalid or has expired."},
            status=400,
        )
    # Scope: only email for this event type for this user.
    set_preference(user, event_type, NotificationDelivery.Channel.EMAIL, False)
    label = dict(Notification.EventType.choices).get(event_type, event_type)
    return render(
        request,
        "school/notify_unsubscribe.html",
        {"ok": True, "label": label, "school_name": user.school.name if user.school_id else ""},
    )


@login_required
@require_GET
def notification_open(request, pk):
    """Mark read and follow the notification link."""
    notification = get_object_or_404(
        Notification, pk=pk, school=request.user.school, recipient=request.user
    )
    mark_read(request.user, notification)
    if notification.link and notification.link.startswith("/"):
        return redirect(notification.link)
    return redirect("notifications")
