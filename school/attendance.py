"""Daily attendance on top of the Phase 2 workflow.

One WorkItem (kind=attendance) per section per day per revision. Marks hang off
that item. Parents and the office read the live version only through
`live_version`.
"""

from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.db.models import Count, Prefetch, Q
from django.utils import timezone

from workflow import rules
from workflow.models import WorkItem
from workflow.services import (
    WorkflowError,
    create_item,
    edit_attendance_marks,
    request_correction,
    submit,
)

from .calendar import day_status, is_working_day
from .models import AttendanceMark, Section, Student, User

STATUS_TONE = {
    AttendanceMark.Status.PRESENT: "ready",
    AttendanceMark.Status.ABSENT: "problem",
    AttendanceMark.Status.LATE: "attention",
    AttendanceMark.Status.ON_LEAVE: "info",
}

STATUS_LABEL = dict(AttendanceMark.Status.choices)


def school_today():
    return timezone.localdate()


def live_version(section, day):
    """The live published register for this section and day. One place for everyone."""
    return (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.ATTENDANCE,
            section=section,
            day=day,
            state=WorkItem.State.PUBLISHED,
            superseded_at__isnull=True,
        )
        .select_related("submitted_by", "created_by", "section")
        .prefetch_related("attendance_marks")
        .order_by("-revision", "-pk")
        .first()
    )


def open_item_for(section, day):
    """Draft, returned, or submitted correction still in flight for this day."""
    return (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.ATTENDANCE,
            section=section,
            day=day,
            superseded_at__isnull=True,
        )
        .exclude(state=WorkItem.State.PUBLISHED)
        .select_related("submitted_by", "created_by", "supersedes")
        .prefetch_related("attendance_marks")
        .order_by("-revision", "-pk")
        .first()
    )


def register_for_editor(section, day):
    """Item the teacher or office is working on: open draft/correction, else live."""
    open_item = open_item_for(section, day)
    if open_item is not None:
        return open_item
    return live_version(section, day)


def active_students(section):
    """Students who still appear on new registers (not archived)."""
    return section.students.filter(archived_at__isnull=True).order_by("roll_number", "full_name")


def sections_for_day(school):
    return (
        Section.objects.filter(school=school, archived_at__isnull=True)
        .select_related("class_teacher__user")
        .annotate(student_count=Count("students", filter=Q(students__archived_at__isnull=True)))
        .order_by("grade_sort", "name")
    )


def waiting_count(school, day, teacher=None):
    if not is_working_day(school, day):
        return 0
    sections = Section.objects.filter(school=school, archived_at__isnull=True).filter(
        students__archived_at__isnull=True
    )
    if teacher is not None:
        sections = sections.filter(class_teacher=teacher)
    live_ids = WorkItem.objects.filter(
        kind=WorkItem.Kind.ATTENDANCE,
        day=day,
        state=WorkItem.State.PUBLISHED,
        superseded_at__isnull=True,
        section__in=sections,
    ).values_list("section_id", flat=True)
    return sections.exclude(pk__in=live_ids).distinct().count()


def can_view_section(user, section):
    if not user.is_authenticated or user.school_id != section.school_id:
        return False
    if getattr(section, "archived_at", None) is not None:
        return user.role in (User.Role.ADMIN, User.Role.COORDINATOR, User.Role.MANAGEMENT)
    if user.role in (User.Role.ADMIN, User.Role.COORDINATOR, User.Role.MANAGEMENT):
        return True
    if user.role == User.Role.TEACHER:
        return section.class_teacher_id is not None and section.class_teacher.user_id == user.id
    return False


def can_mark(user, section, day=None):
    """Who may take or change marks on this section's register for `day`."""
    day = day or school_today()
    if getattr(section, "archived_at", None) is not None:
        return False
    if not can_view_section(user, section):
        return False
    if user.role == User.Role.MANAGEMENT:
        return False
    if user.role == User.Role.TEACHER:
        return section.class_teacher_id is not None and section.class_teacher.user_id == user.id
    if day < school_today():
        return user.role in (User.Role.ADMIN, User.Role.COORDINATOR)
    if user.role == User.Role.ADMIN:
        # Today: admin only fills in when no class teacher is assigned.
        return section.class_teacher_id is None
    return False


def can_open_late_entry(user, section, day):
    if day >= school_today():
        return False
    if getattr(section, "archived_at", None) is not None:
        return False
    if not is_working_day(section.school, day):
        return False
    if live_version(section, day) is not None or open_item_for(section, day) is not None:
        return False
    return user.role in (User.Role.ADMIN, User.Role.COORDINATOR) and user.school_id == section.school_id


def can_start_cover(user, section, day):
    """Office may open a cover register when the class teacher is absent and none exists yet."""
    from school import access

    if not access.can_mark_as_cover(user, section, day):
        return False
    if not is_working_day(section.school, day):
        return False
    if live_version(section, day) is not None or open_item_for(section, day) is not None:
        return False
    return True


def section_has_open_register(section):
    """Any draft, returned, or in-review attendance item still open for this section."""
    return (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.ATTENDANCE,
            section=section,
            superseded_at__isnull=True,
        )
        .exclude(state=WorkItem.State.PUBLISHED)
        .exists()
    )


def ensure_register(actor, section, day, *, cover_reason=""):
    """Open today's draft (or a late-entry / cover draft) with every active student Present."""
    if day > school_today():
        raise WorkflowError("You cannot take attendance for a future day.")
    if getattr(section, "archived_at", None) is not None:
        raise WorkflowError("This section is archived.")
    status = day_status(section.school, day)
    if not status["working"]:
        if status["reason"] == "holiday":
            raise WorkflowError(
                f"No school on this day ({status['label']}). "
                "Add a special working day in the calendar if attendance is needed."
            )
        raise WorkflowError(
            "This day is a weekly off. "
            "Add a special working day in the calendar if attendance is needed."
        )
    existing = register_for_editor(section, day)
    if existing is not None:
        return existing
    late_entry = day < school_today()
    covering = bool(cover_reason)
    if covering:
        from school import access

        if not access.can_mark_as_cover(actor, section, day):
            raise PermissionDenied
        reason = " ".join(cover_reason.split())
        if not reason:
            raise WorkflowError("Say why you are marking this as cover.")
        cover_for = section.class_teacher
    elif late_entry:
        if not can_open_late_entry(actor, section, day):
            raise WorkflowError("Only the office can open a register for a past day.")
        cover_for = None
        reason = ""
    elif not can_mark(actor, section, day):
        raise PermissionDenied
    else:
        cover_for = None
        reason = ""
    # Owner is the class teacher when there is one, otherwise an admin (workflow owner roles).
    if actor.role == User.Role.TEACHER:
        owner = actor
    elif section.class_teacher_id and section.class_teacher.user_id:
        owner = section.class_teacher.user
    elif actor.role == User.Role.ADMIN:
        owner = actor
    else:
        owner = (
            User.objects.filter(
                school=section.school,
                role=User.Role.ADMIN,
                is_active=True,
                archived_at__isnull=True,
            )
            .order_by("pk")
            .first()
        )
        if owner is None:
            raise WorkflowError("This school needs an admin before a late register can be opened.")
    title = f"{section.label} · {day.isoformat()}"
    item = create_item(
        actor=actor,
        owner=owner,
        school=section.school,
        kind=WorkItem.Kind.ATTENDANCE,
        title=title,
        section=section,
        day=day,
        late_entry=late_entry,
        cover_for=cover_for,
        cover_reason=reason,
    )
    students = list(active_students(section))
    if students:
        AttendanceMark.objects.bulk_create(
            [
                AttendanceMark(
                    school=section.school,
                    work_item=item,
                    student=student,
                    status=AttendanceMark.Status.PRESENT,
                )
                for student in students
            ]
        )
    return item


def mark_rows(section, item, missing_ids=(), chosen=None):
    saved = {}
    if item is not None:
        saved = {mark.student_id: mark.status for mark in item.attendance_marks.all()}
    if chosen:
        saved.update(chosen)
    rows = []
    for student in active_students(section):
        rows.append(
            {
                "student": student,
                "status": saved.get(student.pk, AttendanceMark.Status.PRESENT),
                "missing": student.pk in missing_ids,
            }
        )
    return rows


def tally(item):
    counts = {status: 0 for status in AttendanceMark.Status.values}
    if item is None:
        return counts
    for row in item.attendance_marks.values("status").annotate(total=Count("pk")):
        counts[row["status"]] = row["total"]
    return counts


def child_mark(student, day):
    from .models import is_leave_only_register

    status = day_status(student.school, day)
    if not status["working"]:
        if status["reason"] == "holiday":
            word = f"No school today — {status['label']}"
        else:
            word = "No school today — weekly off"
        return {
            "word": word,
            "tone": "info",
            "mark": None,
            "item": None,
            "no_school": True,
            "day_status": status,
        }
    item = live_version(student.section, day)
    if item is None:
        return {"word": "Not marked yet", "tone": "later", "mark": None, "item": None}
    mark = next((m for m in item.attendance_marks.all() if m.student_id == student.pk), None)
    if mark is None:
        mark = AttendanceMark.objects.filter(work_item=item, student=student).first()
    if mark is None:
        word = "Not marked yet"
        if is_leave_only_register(item):
            word = "Not marked yet"
        return {
            "word": word,
            "tone": "later",
            "mark": None,
            "item": item,
            "leave_only": is_leave_only_register(item),
        }
    return {
        "word": mark.get_status_display(),
        "tone": STATUS_TONE[mark.status],
        "mark": mark,
        "item": item,
        "leave_only": is_leave_only_register(item),
    }


def child_history(student, days=30):
    """Live marks for the last `days`, newest first. Drafts and corrections are skipped."""
    today = school_today()
    start = today - timedelta(days=days - 1)
    items = (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.ATTENDANCE,
            section_id=student.section_id,
            day__gte=start,
            day__lte=today,
            state=WorkItem.State.PUBLISHED,
            superseded_at__isnull=True,
        )
        .prefetch_related(
            Prefetch(
                "attendance_marks",
                queryset=AttendanceMark.objects.filter(student=student),
            )
        )
        .order_by("-day")
    )
    rows = []
    for item in items:
        mark = item.attendance_marks.all()[0] if item.attendance_marks.all() else None
        rows.append(
            {
                "day": item.day,
                "word": mark.get_status_display() if mark else "Not marked yet",
                "tone": STATUS_TONE[mark.status] if mark else "later",
                "late_entry": item.late_entry,
            }
        )
    return rows


def posted_statuses(students, data):
    allowed = set(AttendanceMark.Status.values)
    chosen = {}
    missing = []
    for student in students:
        value = (data.get(f"status-{student.pk}") or "").strip()
        if value not in allowed:
            missing.append(student.pk)
        else:
            chosen[student.pk] = value
    return chosen, missing


def submitted_after_cutoff(item):
    """True when this register was submitted after the school cutoff on the same day.

    Derived from submitted_at and the school's cutoff. Does not block edits or corrections.
    """
    if item is None or item.kind != WorkItem.Kind.ATTENDANCE:
        return False
    if item.submitted_at is None or item.day is None:
        return False
    local = timezone.localtime(item.submitted_at)
    if local.date() != item.day:
        return False
    deadline = rules.attendance_edit_deadline(item.submitted_at, item.school)
    return item.submitted_at >= deadline


def section_status(section, day, live, open_item, now=None):
    """Office board label for one section today."""
    now = now or timezone.now()
    cutoff = rules.attendance_edit_deadline(now, section.school)
    after_cutoff = now >= cutoff
    status = day_status(section.school, day)
    if not status["working"]:
        label = status["label"] if status["reason"] == "holiday" else "Weekly off"
        if status["reason"] == "holiday":
            label = "Holiday" if label == "Holiday" else f"Holiday — {label}"
        return {
            "label": label,
            "tone": "info",
            "missing_after_cutoff": False,
            "item": None,
            "no_school": True,
            "day_status": status,
        }
    if section.student_count == 0:
        return {"label": "No students", "tone": "info", "missing_after_cutoff": False}
    if open_item is not None and open_item.supersedes_id:
        return {
            "label": "Correction pending",
            "tone": "attention",
            "missing_after_cutoff": False,
            "item": open_item,
        }
    if open_item is not None and open_item.state in rules.OPEN_FOR_AUTHOR:
        return {
            "label": "Draft",
            "tone": "later",
            "missing_after_cutoff": False,
            "item": open_item,
        }
    if live is not None:
        return {
            "label": "Submitted (live)",
            "tone": "ready",
            "missing_after_cutoff": False,
            "item": live,
        }
    return {
        "label": "Not started",
        "tone": "attention",
        "missing_after_cutoff": after_cutoff,
        "item": None,
    }


def save_and_maybe_submit(actor, item, statuses, *, do_submit):
    """Persist marks through the workflow service, then optionally submit."""
    try:
        item = edit_attendance_marks(item, actor, statuses)
    except WorkflowError as exc:
        if "nothing to change" not in str(exc):
            raise
        item = WorkItem.objects.get(pk=item.pk)
    if do_submit:
        item = submit(item, actor)
    return item


def start_correction(actor, item, reason):
    return request_correction(item, actor, reason)


def can_late_arrival(user, item, now=None):
    """True when this person may flip Absent→Late on the live register right now."""
    from workflow.services import _can_record_late_arrival

    now = now or timezone.now()
    if item is None:
        return False
    if item.kind != WorkItem.Kind.ATTENDANCE:
        return False
    if item.state != WorkItem.State.PUBLISHED or item.superseded_at is not None:
        return False
    if item.day != school_today():
        return False
    if rules.within_attendance_edit_window(item, now):
        return False
    if now >= rules.late_arrival_deadline(now, item.school):
        return False
    if item.corrections.filter(state__in=rules.OPEN_CORRECTION).exists():
        return False
    return _can_record_late_arrival(user, item)


def can_direct_correct(user, item, now=None):
    from school import access

    now = now or timezone.now()
    if item is None or item.kind != WorkItem.Kind.ATTENDANCE:
        return False
    if not rules.is_relaxed_approval(item.school):
        return False
    if item.state != WorkItem.State.PUBLISHED or item.superseded_at is not None:
        return False
    if rules.within_attendance_edit_window(item, now):
        return False
    if item.corrections.filter(state__in=rules.OPEN_CORRECTION).exists():
        return False
    return access.can_review_work_item(user, item)


def editor_mode(user, item, now=None):
    """What the signed-in person may do on this register right now."""
    now = now or timezone.now()
    if item is None:
        return {
            "can_edit": False,
            "can_submit": False,
            "can_correct": False,
            "can_approve": False,
            "can_return": False,
            "can_late_arrival": False,
            "can_direct_correct": False,
            "read_only": True,
            "within_cutoff": False,
            "keys": [],
            "approval_mode": "",
        }
    from school import access
    from workflow.services import actions_for

    keys = actions_for(user, item, now=now)
    can_edit_marks = False
    if access.can_edit_work_item(user, item) and item.school.access_state() == item.school.Access.FULL:
        if item.state in rules.OPEN_FOR_AUTHOR and item.superseded_at is None:
            can_edit_marks = True
        elif rules.within_attendance_edit_window(item, now):
            can_edit_marks = True
    return {
        "can_edit": can_edit_marks,
        "can_submit": "submit" in keys,
        "can_correct": "correct" in keys,
        "can_approve": "approve" in keys,
        "can_return": "return" in keys,
        "can_late_arrival": can_late_arrival(user, item, now),
        "can_direct_correct": can_direct_correct(user, item, now),
        "read_only": not can_edit_marks,
        "within_cutoff": rules.within_attendance_edit_window(item, now),
        "keys": keys,
        "approval_mode": rules.approval_mode_for(item.school),
    }


def mark_diff(old_marks, new_marks):
    """Human lines of status changes for the corrections inbox."""
    by_id = {}
    for row in old_marks or []:
        by_id[row.get("student_id")] = {"name": row.get("name", ""), "old": row.get("status", ""), "new": ""}
    for row in new_marks or []:
        entry = by_id.setdefault(
            row.get("student_id"),
            {"name": row.get("name", ""), "old": "", "new": ""},
        )
        entry["name"] = row.get("name", entry["name"])
        entry["new"] = row.get("status", "")
    rows = []
    for entry in by_id.values():
        if entry["old"] == entry["new"]:
            continue
        old_label = STATUS_LABEL.get(entry["old"], entry["old"] or "—")
        new_label = STATUS_LABEL.get(entry["new"], entry["new"] or "—")
        rows.append({"name": entry["name"], "old": old_label, "new": new_label})
    return rows


def pending_corrections(school):
    return (
        WorkItem.objects.filter(
            school=school,
            kind=WorkItem.Kind.ATTENDANCE,
            supersedes__isnull=False,
            state=WorkItem.State.SUBMITTED,
            superseded_at__isnull=True,
        )
        .select_related("section", "submitted_by", "created_by", "supersedes")
        .prefetch_related("attendance_marks", "events")
        .order_by("submitted_at", "pk")
    )


def revisions_for(section, day):
    return (
        WorkItem.objects.filter(
            kind=WorkItem.Kind.ATTENDANCE,
            section=section,
            day=day,
        )
        .select_related("submitted_by", "created_by", "published_by")
        .order_by("-revision", "-pk")
    )
