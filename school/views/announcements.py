"""Announcement list, compose, withdraw, attachment download."""

from datetime import datetime

from django.contrib import messages
from django.http import FileResponse, Http404, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ..access import role_required
from ..announcements import (
    AnnouncementError,
    can_post_announcements,
    create_announcement,
    mark_announcement_read,
    office_announcement_queryset,
    publish_announcement,
    unread_ids_for,
    user_can_see_announcement,
    visible_announcements_for,
    withdraw_announcement,
    attachment_absolute_path,
)
from ..models import Announcement, Section, User
from ..people_services import PeopleError


def _parse_optional_dt(raw):
    raw = (raw or "").strip()
    if not raw:
        return None
    # HTML datetime-local is naive local time.
    if "T" in raw and len(raw) == 16:
        raw = raw + ":00"
    dt = parse_datetime(raw)
    if dt is None:
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


@role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.TEACHER,
    User.Role.PARENT,
    User.Role.MANAGEMENT,
)
def announcement_list(request):
    user = request.user
    if can_post_announcements(user):
        rows = list(office_announcement_queryset(user.school)[:100])
        return render(
            request,
            "school/announcements_office.html",
            {"announcements": rows, "can_post": True},
        )
    rows = list(visible_announcements_for(user)[:50])
    unread = unread_ids_for(user, rows)
    return render(
        request,
        "school/announcements_inbox.html",
        {"announcements": rows, "unread_ids": unread},
    )


@role_required(User.Role.ADMIN, User.Role.COORDINATOR)
def announcement_create(request):
    school = request.user.school
    sections = Section.objects.filter(school=school, archived_at__isnull=True).order_by(
        "grade_sort", "name"
    )
    errors = []
    if request.method == "POST":
        title = request.POST.get("title", "")
        body = request.POST.get("body", "")
        audience = request.POST.get("audience", Announcement.Audience.SCHOOL)
        section_ids = [int(x) for x in request.POST.getlist("sections") if str(x).isdigit()]
        publish_now = request.POST.get("publish_now") == "1"
        publish_at = _parse_optional_dt(request.POST.get("publish_at"))
        expires_at = _parse_optional_dt(request.POST.get("expires_at"))
        attachment = request.FILES.get("attachment")
        try:
            create_announcement(
                actor=request.user,
                school=school,
                title=title,
                body=body,
                audience=audience,
                section_ids=section_ids,
                publish_at=publish_at,
                expires_at=expires_at,
                publish_now=publish_now,
                attachment=attachment,
            )
            messages.success(request, "Announcement saved.")
            return redirect("announcements")
        except (AnnouncementError, PeopleError) as exc:
            errors = list(exc.messages) if hasattr(exc, "messages") else [str(exc)]
        except PermissionError:
            return HttpResponseForbidden()
    return render(
        request,
        "school/announcement_form.html",
        {
            "sections": sections,
            "errors": errors,
            "audiences": Announcement.Audience.choices,
        },
    )


@role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.TEACHER,
    User.Role.PARENT,
    User.Role.MANAGEMENT,
)
def announcement_detail(request, pk):
    announcement = get_object_or_404(Announcement, pk=pk, school=request.user.school)
    if not user_can_see_announcement(request.user, announcement):
        raise Http404
    if announcement.status == Announcement.Status.PUBLISHED and not can_post_announcements(
        request.user
    ):
        mark_announcement_read(request.user, announcement)
    return render(
        request,
        "school/announcement_detail.html",
        {
            "announcement": announcement,
            "can_manage": can_post_announcements(request.user),
        },
    )


@role_required(User.Role.ADMIN, User.Role.COORDINATOR)
def announcement_withdraw(request, pk):
    announcement = get_object_or_404(Announcement, pk=pk, school=request.user.school)
    if request.method != "POST":
        return redirect("announcement_detail", pk=pk)
    try:
        withdraw_announcement(request.user, announcement)
        messages.success(request, "Announcement withdrawn.")
    except (AnnouncementError, PeopleError) as exc:
        messages.error(request, str(exc.messages[0] if hasattr(exc, "messages") else exc))
    return redirect("announcements")


@role_required(User.Role.ADMIN, User.Role.COORDINATOR)
def announcement_publish(request, pk):
    announcement = get_object_or_404(Announcement, pk=pk, school=request.user.school)
    if request.method != "POST":
        return redirect("announcement_detail", pk=pk)
    try:
        publish_announcement(request.user, announcement)
        messages.success(request, "Announcement published.")
    except (AnnouncementError, PeopleError) as exc:
        messages.error(request, str(exc.messages[0] if hasattr(exc, "messages") else exc))
    return redirect("announcement_detail", pk=pk)


@role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.TEACHER,
    User.Role.PARENT,
    User.Role.MANAGEMENT,
)
def announcement_attachment(request, pk):
    """Stream attachment after audience ACL. Never expose a bare MEDIA URL."""
    announcement = get_object_or_404(Announcement, pk=pk, school=request.user.school)
    if not user_can_see_announcement(request.user, announcement):
        raise Http404
    if not can_post_announcements(request.user):
        if not announcement.is_visible_now():
            raise Http404
    path = attachment_absolute_path(announcement)
    if path is None:
        raise Http404
    return FileResponse(
        path.open("rb"),
        as_attachment=True,
        filename=announcement.attachment_name or path.name,
        content_type=announcement.attachment_content_type or "application/octet-stream",
    )
