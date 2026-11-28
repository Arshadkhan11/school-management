"""School announcements: create, schedule, withdraw, audience targeting, attachments."""

from __future__ import annotations

import mimetypes
import uuid
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from .calendar import record_school_audit
from .models import (
    Announcement,
    AnnouncementRead,
    AnnouncementTarget,
    ParentLink,
    School,
    SchoolAuditEvent,
    Section,
    Teacher,
    User,
)
from .people_services import require_writable_school

# Defaults (also listed in the Phase 7bc report).
ANNOUNCEMENT_POST_RATE_LIMIT = 30  # per user per hour
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
ALLOWED_ATTACHMENT_TYPES = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
        "application/pdf",
    }
)
ALLOWED_ATTACHMENT_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".pdf"})


class AnnouncementError(ValidationError):
    """Plain-language refusal for announcement screens."""


def can_post_announcements(user):
    return (
        user.is_authenticated
        and user.school_id is not None
        and user.role in (User.Role.ADMIN, User.Role.COORDINATOR)
    )


def can_manage_announcement(user, announcement):
    return can_post_announcements(user) and user.school_id == announcement.school_id


def _check_post_rate(school, actor):
    key = f"announce-post:{school.pk}:{actor.pk}"
    count = cache.get(key, 0)
    if count >= ANNOUNCEMENT_POST_RATE_LIMIT:
        raise AnnouncementError("Too many announcements in the last hour. Wait and try again.")
    cache.set(key, count + 1, timeout=3600)


def _sniff_content_type(raw: bytes, filename: str) -> str:
    """Prefer magic bytes over the client Content-Type header."""
    name = (filename or "").lower()
    ext = Path(name).suffix
    if raw.startswith(b"%PDF"):
        return "application/pdf"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a"):
        return "image/gif"
    if len(raw) >= 12 and raw[0:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    guessed, _ = mimetypes.guess_type(name)
    if guessed in ALLOWED_ATTACHMENT_TYPES and ext in ALLOWED_ATTACHMENT_EXTENSIONS:
        return guessed
    raise AnnouncementError("Attachments must be an image (JPEG, PNG, GIF, WebP) or a PDF.")


def store_attachment(uploaded) -> dict:
    """Save outside the web root. Returns path metadata; caller owns the Announcement row."""
    if uploaded is None:
        return {}
    raw = uploaded.read()
    size = len(raw)
    if size == 0:
        raise AnnouncementError("The attachment is empty.")
    if size > MAX_ATTACHMENT_BYTES:
        raise AnnouncementError("Attachments must be 5 MB or smaller.")
    filename = Path(getattr(uploaded, "name", "") or "file").name
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_ATTACHMENT_EXTENSIONS:
        raise AnnouncementError("Attachments must be an image (JPEG, PNG, GIF, WebP) or a PDF.")
    content_type = _sniff_content_type(raw, filename)
    if content_type not in ALLOWED_ATTACHMENT_TYPES:
        raise AnnouncementError("Attachments must be an image (JPEG, PNG, GIF, WebP) or a PDF.")
    media_root = Path(settings.MEDIA_ROOT)
    media_root.mkdir(parents=True, exist_ok=True)
    relative = Path("announcements") / f"{uuid.uuid4().hex}{ext}"
    absolute = media_root / relative
    absolute.parent.mkdir(parents=True, exist_ok=True)
    absolute.write_bytes(raw)
    return {
        "attachment_name": filename[:200],
        "attachment_path": str(relative).replace("\\", "/"),
        "attachment_content_type": content_type,
        "attachment_size": size,
    }


def _clear_attachment_files(meta: dict):
    path = (meta or {}).get("attachment_path")
    if not path:
        return
    absolute = Path(settings.MEDIA_ROOT) / path
    try:
        absolute.unlink(missing_ok=True)
    except OSError:
        pass


def create_announcement(
    *,
    actor,
    school,
    title,
    body,
    audience,
    section_ids=None,
    publish_at=None,
    expires_at=None,
    publish_now=False,
    attachment=None,
):
    if not can_post_announcements(actor) or actor.school_id != school.pk:
        raise PermissionDenied
    require_writable_school(school)
    _check_post_rate(school, actor)
    title = " ".join((title or "").split())
    body = (body or "").replace("\r\n", "\n").strip()
    if not title:
        raise AnnouncementError("Add a title.")
    if not body:
        raise AnnouncementError("Add a message.")
    if len(title) > 200:
        raise AnnouncementError("Keep the title under 200 characters.")
    if audience not in Announcement.Audience.values:
        raise AnnouncementError("Choose whole school or selected sections.")
    section_ids = list(section_ids or [])
    sections = []
    if audience == Announcement.Audience.SECTIONS:
        if not section_ids:
            raise AnnouncementError("Choose at least one class or section.")
        sections = list(
            Section.objects.filter(
                school=school, pk__in=section_ids, archived_at__isnull=True
            )
        )
        if len(sections) != len(set(section_ids)):
            raise AnnouncementError("Choose sections from this school.")
    now = timezone.now()
    if publish_now:
        publish_at = now
        status = Announcement.Status.PUBLISHED
    elif publish_at and publish_at <= now:
        status = Announcement.Status.PUBLISHED
    else:
        status = Announcement.Status.DRAFT
    if expires_at and publish_at and expires_at <= publish_at:
        raise AnnouncementError("The expiry must be after the publish time.")
    meta = store_attachment(attachment) if attachment is not None else {}
    try:
        with transaction.atomic():
            announcement = Announcement.objects.create(
                school=school,
                title=title,
                body=body,
                audience=audience,
                status=status,
                publish_at=publish_at,
                expires_at=expires_at,
                created_by=actor,
                **meta,
            )
            if audience == Announcement.Audience.SECTIONS:
                AnnouncementTarget.objects.bulk_create(
                    [
                        AnnouncementTarget(
                            school=school, announcement=announcement, section=section
                        )
                        for section in sections
                    ]
                )
            action = (
                SchoolAuditEvent.Action.ANNOUNCEMENT_PUBLISH
                if status == Announcement.Status.PUBLISHED
                else SchoolAuditEvent.Action.ANNOUNCEMENT_CREATE
            )
            record_school_audit(
                school,
                actor,
                action,
                note=f"Announcement {announcement.pk}",
                new_value={
                    "announcement_id": announcement.pk,
                    "audience": audience,
                    "status": status,
                    "has_attachment": bool(meta),
                },
            )
    except Exception:
        _clear_attachment_files(meta)
        raise
    return announcement


def withdraw_announcement(actor, announcement):
    if not can_manage_announcement(actor, announcement):
        raise PermissionDenied
    require_writable_school(announcement.school)
    if announcement.status == Announcement.Status.WITHDRAWN:
        raise AnnouncementError("This announcement is already withdrawn.")
    with transaction.atomic():
        announcement.status = Announcement.Status.WITHDRAWN
        announcement.withdrawn_by = actor
        announcement.withdrawn_at = timezone.now()
        announcement.save(
            update_fields=["status", "withdrawn_by", "withdrawn_at", "updated_at"]
        )
        record_school_audit(
            announcement.school,
            actor,
            SchoolAuditEvent.Action.ANNOUNCEMENT_WITHDRAW,
            note=f"Announcement {announcement.pk}",
            new_value={"announcement_id": announcement.pk},
        )
    return announcement


def publish_announcement(actor, announcement, when=None):
    from .notify import announcement_recipients, notify_announcement

    if not can_manage_announcement(actor, announcement):
        raise PermissionDenied
    require_writable_school(announcement.school)
    if announcement.status == Announcement.Status.WITHDRAWN:
        raise AnnouncementError("A withdrawn announcement cannot be published.")
    when = when or timezone.now()
    with transaction.atomic():
        announcement.status = Announcement.Status.PUBLISHED
        announcement.publish_at = when
        announcement.save(update_fields=["status", "publish_at", "updated_at"])
        record_school_audit(
            announcement.school,
            actor,
            SchoolAuditEvent.Action.ANNOUNCEMENT_PUBLISH,
            note=f"Announcement {announcement.pk}",
            new_value={"announcement_id": announcement.pk, "publish_at": when.isoformat()},
        )
        try:
            notify_announcement(
                announcement=announcement,
                recipients=announcement_recipients(announcement),
            )
        except Exception:  # noqa: BLE001 — publish must succeed even if notify fails
            import logging

            logging.getLogger("karobapaar.notify").exception(
                "notify_announcement_failed announcement_id=%s", announcement.pk
            )
    return announcement


def office_announcement_queryset(school):
    return (
        Announcement.objects.filter(school=school)
        .annotate(read_count=Count("reads", distinct=True))
        .prefetch_related("targets__section")
        .order_by("-publish_at", "-pk")
    )


def _section_ids_for_user(user):
    """Sections that address this user (child's section, or teacher's class sections)."""
    if user.role == User.Role.PARENT:
        return set(
            ParentLink.objects.filter(school=user.school, parent=user).values_list(
                "student__section_id", flat=True
            )
        )
    if user.role == User.Role.TEACHER:
        teacher = Teacher.objects.filter(school=user.school, user=user).first()
        if teacher is None:
            return set()
        return set(
            Section.objects.filter(
                school=user.school, class_teacher=teacher, archived_at__isnull=True
            ).values_list("pk", flat=True)
        )
    return set()


def visible_announcements_for(user):
    """Published, in window, addressed to this user. Newest first."""
    if not user.is_authenticated or user.school_id is None:
        return Announcement.objects.none()
    now = timezone.now()
    base = Announcement.objects.filter(
        school=user.school,
        status=Announcement.Status.PUBLISHED,
    ).filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now)).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=now)
    )
    if user.role in (User.Role.ADMIN, User.Role.COORDINATOR, User.Role.MANAGEMENT):
        return base.order_by("-publish_at", "-pk")
    section_ids = _section_ids_for_user(user)
    return (
        base.filter(
            Q(audience=Announcement.Audience.SCHOOL)
            | Q(audience=Announcement.Audience.SECTIONS, targets__section_id__in=section_ids)
        )
        .distinct()
        .order_by("-publish_at", "-pk")
    )


def user_can_see_announcement(user, announcement):
    if announcement.school_id != user.school_id:
        return False
    return visible_announcements_for(user).filter(pk=announcement.pk).exists() or (
        can_manage_announcement(user, announcement)
    )


def mark_announcement_read(user, announcement):
    if not user_can_see_announcement(user, announcement):
        raise PermissionDenied
    if announcement.status != Announcement.Status.PUBLISHED:
        return None
    read, _created = AnnouncementRead.objects.get_or_create(
        school=announcement.school,
        announcement=announcement,
        user=user,
    )
    return read


def unread_ids_for(user, announcements):
    ids = [a.pk for a in announcements]
    if not ids:
        return set()
    read = set(
        AnnouncementRead.objects.filter(user=user, announcement_id__in=ids).values_list(
            "announcement_id", flat=True
        )
    )
    return set(ids) - read


def attachment_absolute_path(announcement) -> Path | None:
    if not announcement.attachment_path:
        return None
    root = Path(settings.MEDIA_ROOT).resolve()
    path = (root / announcement.attachment_path).resolve()
    if not str(path).startswith(str(root)):
        return None
    if not path.is_file():
        return None
    return path
