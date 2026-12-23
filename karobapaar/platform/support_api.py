"""Read-only support lookup API for the tech team.

Every call:
- requires a hashed per-person Bearer token (platform user only)
- names a school (slug) in the query string
- is GET only
- is rate-limited
- writes a PlatformAuditEvent (tech-team audit trail)

Never returns passwords, tokens, or session data.
"""

from __future__ import annotations

from datetime import date, datetime

from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import MethodNotAllowed, NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from school.models import (
    Announcement,
    LeaveRequest,
    NotificationDelivery,
    Period,
    School,
    SchoolAuditEvent,
    Section,
    Student,
    Subject,
    Teacher,
    TeacherSubject,
    User,
)
from school.privacy import consent_status_for_section, current_published_notice
from school.tenancy import tenant_context
from school.timetable import live_timetable, open_timetable_for, pending_timetable_reviews
from workflow.models import AuditEvent, WorkItem

# Keys that must never appear in support audit payloads (passwords / credentials).
_FORBIDDEN_AUDIT_KEYS = frozenset(
    {
        "password",
        "temporary_password",
        "credentials",
        "payload",
        "token",
        "raw_password",
    }
)

from .authentication import BearerTokenAuthentication
from .models import PlatformAuditEvent
from .permissions import IsPlatformUser
from .throttling import SupportThrottle

_AUTH = [BearerTokenAuthentication]
_PERM = [IsAuthenticated, IsPlatformUser]


def _token_id(request):
    token = getattr(request, "auth", None)
    return getattr(token, "pk", None)


def _require_school(request):
    raw = (request.query_params.get("school") or "").strip()
    if not raw:
        raise ValidationError({"code": "school_required", "message": "Name the school with ?school=<slug>."})
    school = School.objects.filter(slug=raw).first()
    if school is None and raw.isdigit():
        school = School.objects.filter(pk=int(raw)).first()
    if school is None:
        raise NotFound()
    return school


def _audit(request, action, school, payload):
    PlatformAuditEvent.objects.create(
        actor=request.user,
        action=action,
        school=school,
        source=PlatformAuditEvent.Source.API,
        token_id=_token_id(request),
        payload=payload or {},
    )


def _parse_day(raw):
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError(
            {"code": "bad_date", "message": "Use date=YYYY-MM-DD."}
        ) from exc


class SupportAPIView(APIView):
    authentication_classes = _AUTH
    permission_classes = _PERM
    throttle_classes = [SupportThrottle]
    http_method_names = ["get", "head", "options"]

    def http_method_not_allowed(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)


class UserLookup(SupportAPIView):
    """GET /api/support/v1/users/?school=<slug>&q=<username|email|admission|code>"""

    def get(self, request):
        school = _require_school(request)
        q = " ".join((request.query_params.get("q") or "").split())
        if not q:
            raise ValidationError(
                {"code": "query_required", "message": "Pass q= with a username, email, or admission/employee code."}
            )
        with tenant_context(school):
            users = list(
                User.objects.filter(school=school).filter(Q(username__iexact=q) | Q(email__iexact=q))[:20]
            )
            if not users:
                student = Student.objects.filter(admission_number__iexact=q).select_related("section").first()
                if student is not None:
                    rows = [
                        {
                            "kind": "student",
                            "id": student.pk,
                            "admission_number": student.admission_number,
                            "full_name": student.full_name,
                            "section_id": student.section_id,
                            "section": student.section.label if student.section_id else None,
                            "archived": student.archived_at is not None,
                        }
                    ]
                    _audit(request, "support.user_lookup", school, {"q": q, "hits": 1, "kind": "student"})
                    return Response({"school": school.slug, "results": rows})
                teacher = Teacher.objects.filter(employee_code__iexact=q).select_related("user").first()
                if teacher is not None:
                    users = [teacher.user]
            rows = [
                {
                    "kind": "user",
                    "id": u.pk,
                    "username": u.username,
                    "role": u.role,
                    "is_active": u.is_active,
                    "email": u.email,
                    "full_name": u.full_name,
                }
                for u in users[:20]
            ]
        _audit(request, "support.user_lookup", school, {"q": q, "hits": len(rows)})
        return Response({"school": school.slug, "results": rows})


class UserDetail(SupportAPIView):
    def get(self, request, pk):
        school = _require_school(request)
        with tenant_context(school):
            user = get_object_or_404(User, pk=pk, school=school)
            payload = {
                "id": user.pk,
                "username": user.username,
                "role": user.role,
                "is_active": user.is_active,
                "email": user.email,
                "full_name": user.full_name,
                "must_change_password": user.must_change_password,
            }
        _audit(request, "support.user_detail", school, {"user_id": pk})
        return Response({"school": school.slug, "user": payload})


class SectionLookup(SupportAPIView):
    def get(self, request, pk=None):
        school = _require_school(request)
        with tenant_context(school):
            if pk is not None:
                section = get_object_or_404(Section, pk=pk, school=school)
                rows = [_section_payload(section)]
            else:
                rows = [_section_payload(s) for s in Section.objects.filter(school=school)[:100]]
        _audit(
            request,
            "support.section_lookup",
            school,
            {"section_id": pk, "hits": len(rows)},
        )
        return Response({"school": school.slug, "sections": rows})


def _section_payload(section):
    return {
        "id": section.pk,
        "label": section.label,
        "grade": section.grade,
        "name": section.name,
        "class_teacher_id": section.class_teacher_id,
        "archived": section.archived_at is not None,
        "student_count": section.students.filter(archived_at__isnull=True).count(),
    }


class AttendanceByDate(SupportAPIView):
    """GET /api/support/v1/attendance/?school=&date=YYYY-MM-DD&section="""

    def get(self, request):
        school = _require_school(request)
        day = _parse_day(request.query_params.get("date"))
        if day is None:
            raise ValidationError({"code": "date_required", "message": "Pass date=YYYY-MM-DD."})
        section_id = request.query_params.get("section")
        with tenant_context(school):
            qs = WorkItem.objects.filter(
                school=school,
                kind=WorkItem.Kind.ATTENDANCE,
                day=day,
            ).select_related("section", "submitted_by", "created_by")
            if section_id:
                qs = qs.filter(section_id=section_id)
            items = list(qs.order_by("section_id", "-revision", "-pk")[:50])
            rows = []
            for item in items:
                marks = list(
                    item.attendance_marks.values("student_id", "status")[:500]
                )
                rows.append(
                    {
                        "work_item_id": item.pk,
                        "section_id": item.section_id,
                        "section": item.section.label if item.section_id else None,
                        "revision": item.revision,
                        "state": item.state,
                        "is_live": item.is_live,
                        "late_entry": item.late_entry,
                        "submitted_by": item.submitted_by.username if item.submitted_by_id else None,
                        "mark_count": len(marks),
                        "marks": marks,
                    }
                )
        _audit(
            request,
            "support.attendance_lookup",
            school,
            {"date": day.isoformat(), "section_id": section_id, "hits": len(rows)},
        )
        return Response({"school": school.slug, "date": day.isoformat(), "registers": rows})


def _slot_payload(slot):
    return {
        "id": slot.pk,
        "weekday": slot.weekday,
        "period": {
            "id": slot.period_id,
            "number": slot.period.number,
            "name": slot.period.name,
            "start_time": slot.period.start_time.isoformat() if slot.period.start_time else None,
            "end_time": slot.period.end_time.isoformat() if slot.period.end_time else None,
            "is_break": slot.period.is_break,
        },
        "subject": {
            "id": slot.subject_id,
            "code": slot.subject.code,
            "name": slot.subject.name,
        },
        "teacher": {
            "id": slot.teacher_id,
            "employee_code": slot.teacher.employee_code,
            "username": slot.teacher.user.username,
            "full_name": slot.teacher.user.full_name,
        },
    }


def _timetable_item_payload(item, *, with_slots=False):
    row = {
        "work_item_id": item.pk,
        "revision": item.revision,
        "state": item.state,
        "is_live": item.is_live,
        "superseded_at": item.superseded_at,
        "title": item.title,
        "submitted_by": item.submitted_by.username if item.submitted_by_id else None,
    }
    if with_slots:
        slots = (
            item.timetable_slots.select_related(
                "period", "subject", "teacher__user"
            ).order_by("weekday", "period__number")
        )
        row["slots"] = [_slot_payload(s) for s in slots]
    return row


class TimetableLookup(SupportAPIView):
    """GET /api/support/v1/timetable/?school=&section=&include_pending=0|1

    Returns the live published timetable (Period / Subject / TeacherSubject /
    TimetableSlot). Pending revisions are omitted unless include_pending=1.
    """

    def get(self, request):
        school = _require_school(request)
        section_id = request.query_params.get("section")
        if not section_id:
            raise ValidationError(
                {"code": "section_required", "message": "Pass section=<id> for the class timetable."}
            )
        include_pending = (request.query_params.get("include_pending") or "").lower() in (
            "1",
            "true",
            "yes",
        )
        with tenant_context(school):
            section = get_object_or_404(Section, pk=section_id, school=school)
            section_row = _section_payload(section)
            periods = [
                {
                    "id": p.pk,
                    "number": p.number,
                    "name": p.name,
                    "start_time": p.start_time.isoformat() if p.start_time else None,
                    "end_time": p.end_time.isoformat() if p.end_time else None,
                    "is_break": p.is_break,
                }
                for p in Period.objects.filter(
                    school=school, archived_at__isnull=True
                ).order_by("number")
            ]
            subjects = [
                {"id": s.pk, "code": s.code, "name": s.name}
                for s in Subject.objects.filter(
                    school=school, archived_at__isnull=True
                ).order_by("code")
            ]
            teacher_subjects = [
                {
                    "teacher_id": link.teacher_id,
                    "subject_id": link.subject_id,
                    "subject_code": link.subject.code,
                    "teacher_username": link.teacher.user.username,
                }
                for link in TeacherSubject.objects.filter(school=school).select_related(
                    "teacher__user", "subject"
                )[:200]
            ]
            live = live_timetable(section)
            live_row = (
                _timetable_item_payload(live, with_slots=True) if live is not None else None
            )
            pending = []
            if include_pending:
                open_item = open_timetable_for(section)
                if open_item is not None:
                    pending.append(_timetable_item_payload(open_item, with_slots=True))
                # Other submitted items for this school (review queue context).
                for item in pending_timetable_reviews(school).filter(section=section):
                    if open_item is None or item.pk != open_item.pk:
                        pending.append(_timetable_item_payload(item, with_slots=False))
        _audit(
            request,
            "support.timetable_lookup",
            school,
            {
                "section_id": int(section_id),
                "include_pending": include_pending,
                "live": live_row is not None,
                "pending_count": len(pending),
            },
        )
        return Response(
            {
                "school": school.slug,
                "section": section_row,
                "periods": periods,
                "subjects": subjects,
                "teacher_subjects": teacher_subjects,
                "live": live_row,
                "pending": pending,
            }
        )


class WorkflowItemLookup(SupportAPIView):
    def get(self, request, pk):
        school = _require_school(request)
        with tenant_context(school):
            item = get_object_or_404(WorkItem, pk=pk, school=school)
            events = [
                {
                    "id": e.pk,
                    "action": e.action,
                    "actor": e.actor.username if e.actor_id else None,
                    "state_before": e.state_before,
                    "state_after": e.state_after,
                    "note": e.note,
                    "at": e.at,
                }
                for e in item.events.select_related("actor").order_by("at", "pk")[:100]
            ]
            payload = {
                "id": item.pk,
                "kind": item.kind,
                "title": item.title,
                "state": item.state,
                "revision": item.revision,
                "section_id": item.section_id,
                "day": item.day.isoformat() if item.day else None,
                "is_live": item.is_live,
                "supersedes_id": item.supersedes_id,
                "superseded_at": item.superseded_at,
                "submitted_by": item.submitted_by.username if item.submitted_by_id else None,
                "approved_by": item.approved_by.username if item.approved_by_id else None,
                "events": events,
            }
        _audit(request, "support.workflow_lookup", school, {"work_item_id": pk})
        return Response({"school": school.slug, "item": payload})


def _scrub_audit_value(value):
    """Drop password/credential keys from nested JSON; never return secrets."""
    if isinstance(value, dict):
        return {
            key: _scrub_audit_value(val)
            for key, val in value.items()
            if key not in _FORBIDDEN_AUDIT_KEYS and not str(key).lower().endswith("password")
        }
    if isinstance(value, list):
        return [_scrub_audit_value(item) for item in value]
    return value


class AuditEventSearch(SupportAPIView):
    """Search school workflow AuditEvent and SchoolAuditEvent rows, school-scoped.

    Each row includes ``source``: ``workflow`` or ``school`` so the reader knows
    which audit model it came from. Never returns passwords or credential data.
    """

    def get(self, request):
        school = _require_school(request)
        item_id = request.query_params.get("item")
        action = (request.query_params.get("action") or "").strip()
        since = (request.query_params.get("since") or "").strip()
        source_filter = (request.query_params.get("source") or "").strip().lower()
        if source_filter and source_filter not in ("workflow", "school"):
            raise ValidationError(
                {
                    "code": "bad_source",
                    "message": "Use source=workflow or source=school (or omit for both).",
                }
            )
        since_dt = None
        if since:
            try:
                since_dt = datetime.fromisoformat(since)
            except ValueError as exc:
                raise ValidationError(
                    {"code": "bad_since", "message": "Use since= as an ISO datetime."}
                ) from exc

        rows = []
        with tenant_context(school):
            if source_filter in ("", "workflow"):
                qs = AuditEvent.objects.filter(school=school).select_related("actor", "item")
                if item_id:
                    qs = qs.filter(item_id=item_id)
                if action:
                    qs = qs.filter(action=action)
                if since_dt is not None:
                    qs = qs.filter(at__gte=since_dt)
                for e in qs.order_by("-at", "-pk")[:100]:
                    rows.append(
                        {
                            "source": "workflow",
                            "id": e.pk,
                            "item_id": e.item_id,
                            "action": e.action,
                            "actor": e.actor.username if e.actor_id else None,
                            "state_before": e.state_before,
                            "state_after": e.state_after,
                            "note": e.note,
                            "old_value": _scrub_audit_value(e.old_value),
                            "new_value": _scrub_audit_value(e.new_value),
                            "at": e.at,
                        }
                    )
            if source_filter in ("", "school") and not item_id:
                # SchoolAuditEvent is not tied to a work item; skip when filtering by item=.
                qs = SchoolAuditEvent.objects.filter(school=school).select_related("actor")
                if action:
                    qs = qs.filter(action=action)
                if since_dt is not None:
                    qs = qs.filter(at__gte=since_dt)
                for e in qs.order_by("-at", "-pk")[:100]:
                    rows.append(
                        {
                            "source": "school",
                            "id": e.pk,
                            "item_id": None,
                            "action": e.action,
                            "actor": e.actor.username if e.actor_id else None,
                            "state_before": None,
                            "state_after": None,
                            "note": e.note,
                            "old_value": _scrub_audit_value(e.old_value),
                            "new_value": _scrub_audit_value(e.new_value),
                            "at": e.at,
                        }
                    )
        rows.sort(key=lambda row: (row["at"], row["id"]), reverse=True)
        rows = rows[:100]
        _audit(
            request,
            "support.audit_search",
            school,
            {
                "item_id": item_id,
                "action": action or None,
                "source": source_filter or "both",
                "hits": len(rows),
            },
        )
        return Response({"school": school.slug, "events": rows})


class AnnouncementLookup(SupportAPIView):
    """GET /api/support/v1/announcements/?school=&status=&q="""

    def get(self, request, pk=None):
        school = _require_school(request)
        status = (request.query_params.get("status") or "").strip()
        q = " ".join((request.query_params.get("q") or "").split())
        with tenant_context(school):
            if pk is not None:
                a = get_object_or_404(Announcement, pk=pk, school=school)
                rows = [_announcement_payload(a)]
            else:
                qs = Announcement.objects.filter(school=school).prefetch_related("targets")
                if status:
                    qs = qs.filter(status=status)
                if q:
                    qs = qs.filter(Q(title__icontains=q) | Q(body__icontains=q))
                rows = [_announcement_payload(a) for a in qs.order_by("-publish_at", "-pk")[:50]]
        _audit(
            request,
            "support.announcement_lookup",
            school,
            {"announcement_id": pk, "status": status or None, "q": q or None, "hits": len(rows)},
        )
        return Response({"school": school.slug, "announcements": rows})


def _announcement_payload(a):
    return {
        "id": a.pk,
        "title": a.title,
        "status": a.status,
        "audience": a.audience,
        "publish_at": a.publish_at,
        "expires_at": a.expires_at,
        "has_attachment": a.has_attachment,
        "attachment_name": a.attachment_name or None,
        "created_by": a.created_by.username if a.created_by_id else None,
        "section_ids": [t.section_id for t in a.targets.all()],
        "read_count": a.reads.count(),
        # Body omitted from list noise; include truncated for detail.
        "body_preview": (a.body or "")[:200],
    }


class LeaveLookup(SupportAPIView):
    """GET /api/support/v1/leave/?school=&status=&kind=&student=&teacher="""

    def get(self, request, pk=None):
        school = _require_school(request)
        status = (request.query_params.get("status") or "").strip()
        kind = (request.query_params.get("kind") or "").strip()
        student_id = request.query_params.get("student")
        teacher_id = request.query_params.get("teacher")
        with tenant_context(school):
            if pk is not None:
                leave = get_object_or_404(
                    LeaveRequest.objects.select_related("student", "teacher__user", "submitted_by", "decided_by"),
                    pk=pk,
                    school=school,
                )
                rows = [_leave_payload(leave)]
            else:
                qs = LeaveRequest.objects.filter(school=school).select_related(
                    "student", "teacher__user", "submitted_by", "decided_by"
                )
                if status:
                    qs = qs.filter(status=status)
                if kind:
                    qs = qs.filter(kind=kind)
                if student_id:
                    qs = qs.filter(student_id=student_id)
                if teacher_id:
                    qs = qs.filter(teacher_id=teacher_id)
                rows = [_leave_payload(leave) for leave in qs.order_by("-created_at", "-pk")[:50]]
        _audit(
            request,
            "support.leave_lookup",
            school,
            {
                "leave_id": pk,
                "status": status or None,
                "kind": kind or None,
                "student_id": student_id,
                "teacher_id": teacher_id,
                "hits": len(rows),
            },
        )
        return Response({"school": school.slug, "leave_requests": rows})


def _leave_payload(leave):
    return {
        "id": leave.pk,
        "kind": leave.kind,
        "status": leave.status,
        "from_date": leave.from_date.isoformat(),
        "to_date": leave.to_date.isoformat(),
        "student_id": leave.student_id,
        "student": leave.student.full_name if leave.student_id else None,
        "teacher_id": leave.teacher_id,
        "teacher": leave.teacher.user.username if leave.teacher_id else None,
        "submitted_by": leave.submitted_by.username if leave.submitted_by_id else None,
        "decided_by": leave.decided_by.username if leave.decided_by_id else None,
        "decision_reason": leave.decision_reason or None,
        "reason_preview": (leave.reason or "")[:200],
        "decided_at": leave.decided_at,
        "created_at": leave.created_at,
    }


class NotificationDeliveryLookup(SupportAPIView):
    """GET /api/support/v1/notifications/deliveries/?school=&user=&date=

    Status and error only — no email bodies, titles, or personal content.
    """

    def get(self, request):
        school = _require_school(request)
        user_id = (request.query_params.get("user") or "").strip()
        day = _parse_day(request.query_params.get("date"))
        status = (request.query_params.get("status") or "").strip()
        channel = (request.query_params.get("channel") or "").strip()
        with tenant_context(school):
            qs = NotificationDelivery.objects.filter(school=school).select_related(
                "notification"
            )
            if user_id:
                if not user_id.isdigit():
                    raise ValidationError(
                        {"code": "bad_user", "message": "Pass user=<numeric user id>."}
                    )
                qs = qs.filter(notification__recipient_id=int(user_id))
            if day is not None:
                qs = qs.filter(created_at__date=day)
            if status:
                qs = qs.filter(status=status)
            if channel:
                qs = qs.filter(channel=channel)
            rows = [
                {
                    "id": d.pk,
                    "notification_id": d.notification_id,
                    "recipient_id": d.notification.recipient_id,
                    "event_type": d.notification.event_type,
                    "channel": d.channel,
                    "status": d.status,
                    "attempts": d.attempts,
                    "last_error": d.last_error or None,
                    "provider_message_id": d.provider_message_id or None,
                    "next_attempt_at": d.next_attempt_at,
                    "sent_at": d.sent_at,
                    "created_at": d.created_at,
                }
                for d in qs.order_by("-created_at", "-pk")[:100]
            ]
        _audit(
            request,
            "support.notification_delivery_lookup",
            school,
            {
                "user_id": user_id or None,
                "date": day.isoformat() if day else None,
                "status": status or None,
                "channel": channel or None,
                "hits": len(rows),
            },
        )
        return Response({"school": school.slug, "deliveries": rows})


class ConsentStatusLookup(SupportAPIView):
    """School-wide consent counts for troubleshooting (no personal fields)."""

    def get(self, request):
        school = _require_school(request)
        section_id = (request.query_params.get("section") or "").strip()
        with tenant_context(school):
            notice = current_published_notice(school)
            sections = Section.objects.filter(school=school, archived_at__isnull=True).order_by(
                "grade_sort", "name"
            )
            if section_id:
                if not section_id.isdigit():
                    raise ValidationError(
                        {"code": "bad_section", "message": "Pass section=<numeric section id>."}
                    )
                section = get_object_or_404(Section, pk=int(section_id), school=school)
                status = consent_status_for_section(school, section)
                rows = [
                    {
                        "section_id": section.pk,
                        "section_label": section.label,
                        "total_students": status["total_students"],
                        "accepted": status["accepted"],
                        "missing_count": len(status["missing"]),
                    }
                ]
            else:
                rows = []
                for section in sections:
                    status = consent_status_for_section(school, section)
                    rows.append(
                        {
                            "section_id": section.pk,
                            "section_label": section.label,
                            "total_students": status["total_students"],
                            "accepted": status["accepted"],
                            "missing_count": len(status["missing"]),
                        }
                    )
        payload = {
            "school": school.slug,
            "notice": (
                {
                    "version": notice.version,
                    "language": notice.language,
                    "effective_on": notice.effective_on,
                    "status": notice.status,
                }
                if notice
                else None
            ),
            "sections": rows,
        }
        _audit(
            request,
            "support.consent_status",
            school,
            {
                "section_id": int(section_id) if section_id.isdigit() else None,
                "sections": len(rows),
                "notice_version": notice.version if notice else None,
            },
        )
        return Response(payload)
