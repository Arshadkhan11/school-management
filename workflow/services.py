"""State changes for work items. Views call these functions and do not set state themselves."""

from django.core.exceptions import PermissionDenied
from django.db import OperationalError, transaction
from django.utils import timezone

from school import access
from school.models import School

from . import rules
from .models import AuditEvent, WorkItem


class WorkflowError(Exception):
    """A transition or a field is not allowed. The message is safe to show."""


EDITABLE_FIELDS = {"title", "due_at"}


def _require_full(school):
    if school.access_state() != School.Access.FULL:
        raise WorkflowError(
            "This school cannot be changed right now. The subscription is not in full access."
        )


def create_item(
    *,
    actor,
    owner,
    school,
    kind,
    title,
    section=None,
    due_at=None,
    day=None,
    late_entry=False,
    cover_for=None,
    cover_reason="",
    exam=None,
    subject=None,
    student=None,
    academic_year="",
    term="",
):
    _require_full(school)
    if not access.can_create_work_item(actor, owner):
        raise PermissionDenied
    title = _clean_title(title)
    if kind not in rules.ALL_KINDS:
        raise WorkflowError("Choose attendance, timetable, marks, or a report card.")
    if owner.school_id != school.id:
        raise WorkflowError("Choose a person from this school.")
    if section is not None and section.school_id != school.id:
        raise WorkflowError("Choose a section from this school.")
    if kind == rules.ATTENDANCE and section is None:
        raise WorkflowError("An attendance register needs a section.")
    cover_reason = " ".join((cover_reason or "").split())
    if cover_for is not None:
        if kind != rules.ATTENDANCE:
            raise WorkflowError("Only an attendance register can be marked as cover.")
        if cover_for.school_id != school.id:
            raise WorkflowError("Choose a teacher from this school.")
        if not cover_reason:
            raise WorkflowError("Say why you are marking this as cover.")
    if kind == rules.TIMETABLE and section is None:
        raise WorkflowError("A timetable needs a section.")
    if kind == rules.MARKS and exam is not None and subject is not None and section is None:
        raise WorkflowError("A marks sheet needs a section.")
    if kind == rules.REPORT_CARD and student is not None and student.school_id != school.id:
        raise WorkflowError("Choose a student from this school.")
    revision = 1
    if kind == rules.ATTENDANCE and day is not None and section is not None:
        latest = (
            WorkItem.objects.filter(
                school=school,
                kind=rules.ATTENDANCE,
                section=section,
                day=day,
            )
            .order_by("-revision")
            .values_list("revision", flat=True)
            .first()
        )
        if latest:
            revision = latest + 1
    elif kind == rules.TIMETABLE and section is not None:
        latest = (
            WorkItem.objects.filter(
                school=school,
                kind=rules.TIMETABLE,
                section=section,
            )
            .order_by("-revision")
            .values_list("revision", flat=True)
            .first()
        )
        if latest:
            revision = latest + 1
    elif kind == rules.MARKS and exam is not None and subject is not None and section is not None:
        latest = (
            WorkItem.objects.filter(
                school=school,
                kind=rules.MARKS,
                section=section,
                marks_sheet__exam=exam,
                marks_sheet__subject=subject,
            )
            .order_by("-revision")
            .values_list("revision", flat=True)
            .first()
        )
        if latest:
            revision = latest + 1
    elif kind == rules.REPORT_CARD and student is not None and academic_year and term:
        latest = (
            WorkItem.objects.filter(
                school=school,
                kind=rules.REPORT_CARD,
                report_card__student=student,
                report_card__academic_year=academic_year,
                report_card__term=term,
            )
            .order_by("-revision")
            .values_list("revision", flat=True)
            .first()
        )
        if latest:
            revision = latest + 1
    with transaction.atomic():
        item = WorkItem.objects.create(
            school=school,
            kind=kind,
            title=title,
            section=section,
            day=day,
            late_entry=bool(late_entry),
            cover_for=cover_for,
            cover_reason=cover_reason,
            state=WorkItem.State.DRAFT,
            revision=revision,
            created_by=owner,
            due_at=due_at,
        )
        if kind == rules.MARKS and exam is not None and subject is not None and section is not None:
            from school.models import MarksSheet

            MarksSheet.objects.create(
                school=school,
                work_item=item,
                exam=exam,
                subject=subject,
                section=section,
            )
        if kind == rules.REPORT_CARD and student is not None and academic_year and term:
            from school.models import ReportCard

            ReportCard.objects.create(
                school=school,
                work_item=item,
                student=student,
                academic_year=academic_year,
                term=term,
            )
        if cover_for is not None:
            note = f"Cover for {cover_for.user.full_name}. {cover_reason}"
        elif late_entry:
            note = "Late entry."
        else:
            note = ""
        _record(item, actor, AuditEvent.Action.CREATE, "", None, _values(item), note)
        return item


def submit(item, actor):
    with transaction.atomic():
        if item.kind == rules.TIMETABLE:
            # Always the school first, then the item, so two edits cannot deadlock.
            from school.timetable import lock_school_timetables

            lock_school_timetables(item.school)
        item = _lock(item)
        _require_full(item.school)
        if not access.can_submit_work_item(actor, item):
            raise PermissionDenied
        if item.superseded_at is not None:
            raise WorkflowError("This item has been superseded and cannot be submitted.")
        if item.state not in rules.OPEN_FOR_AUTHOR:
            raise WorkflowError(
                f"You cannot submit this {item.get_kind_display()} while it is {item.get_state_display().lower()}."
            )
        now = timezone.now()
        old = _values(item)
        before = item.state
        mark_old = mark_new = None
        if item.kind == rules.ATTENDANCE:
            _assert_every_student_marked(item)
            mark_old, mark_new = _attendance_submit_mark_payloads(item)
            old = {**old, "marks": mark_old}
        if item.kind == rules.TIMETABLE:
            _assert_timetable_ready_to_submit(item)
        if item.kind == rules.MARKS:
            from school.marks import assert_marks_ready_to_submit

            assert_marks_ready_to_submit(item)
            mark_old = _academic_marks_payload(item)
            old = {**old, "marks": mark_old}
        item.submitted_by = actor
        item.submitted_at = now
        if rules.live_on_submit(item):
            # First register submit. No reviewer. This is the live version.
            item.state = WorkItem.State.PUBLISHED
            item.published_by = actor
            item.published_at = now
            item.edit_until = rules.attendance_edit_deadline(now, item.school)
            if item.cover_for_id:
                teacher = item.cover_for.user.full_name
                note = f"Marked by {actor.full_name} as cover for {teacher}"
                if item.cover_reason:
                    note = f"{note}. {item.cover_reason}"
            else:
                note = "Attendance goes live when it is submitted."
        else:
            # Timetable/marks/report card, or an attendance correction.
            item.state = WorkItem.State.SUBMITTED
            note = (
                "Attendance correction waiting for approval."
                if rules.attendance_correction(item)
                else ""
            )
        item.save()
        new = _values(item)
        if mark_new is not None:
            new = {**new, "marks": mark_new}
        if item.kind == rules.MARKS and getattr(item, "marks_sheet", None) is not None:
            new = {**new, "marks": _academic_marks_payload(item)}
        _record(item, actor, AuditEvent.Action.SUBMIT, before, old, new, note)
        if item.state == WorkItem.State.PUBLISHED and item.kind == rules.ATTENDANCE:
            from school.notify import on_attendance_published, run_notify_hook

            run_notify_hook("on_attendance_published", lambda: on_attendance_published(item))
        return item


def edit(item, actor, changes, note=""):
    with transaction.atomic():
        item = _lock(item)
        _require_full(item.school)
        if not access.can_edit_work_item(actor, item):
            raise PermissionDenied
        now = timezone.now()
        if not rules.edit_is_open(item, now):
            if (
                item.kind == rules.ATTENDANCE
                and item.state == WorkItem.State.PUBLISHED
                and item.superseded_at is None
            ):
                cutoff = rules.attendance_cutoff_for(item.school).strftime("%H:%M")
                raise WorkflowError(
                    f"The {cutoff} edit cutoff has passed. Send a correction request instead of editing this register."
                )
            raise WorkflowError(
                f"You cannot edit this {item.get_kind_display()} while it is {item.get_state_display().lower()}."
            )
        if set(changes) - EDITABLE_FIELDS:
            raise WorkflowError("Those fields cannot be edited on a work item.")
        old = _values(item)
        if "title" in changes:
            item.title = _clean_title(changes["title"])
        if "due_at" in changes:
            item.due_at = changes["due_at"]
        new = _values(item)
        if not changes or old == new:
            raise WorkflowError("There is nothing to change.")
        before = item.state
        item.save()
        _record(item, actor, AuditEvent.Action.EDIT, before, old, new, note)
        return item


def return_to_author(item, actor, note):
    note = " ".join((note or "").split())
    with transaction.atomic():
        item = _lock(item)
        _require_full(item.school)
        if not access.can_review_work_item(actor, item):
            raise PermissionDenied
        if not note:
            raise WorkflowError("Say why you are returning this, so the author knows what to fix.")
        if item.kind == rules.ATTENDANCE and not rules.attendance_correction(item):
            raise WorkflowError("Attendance is not reviewed. It goes live when the teacher submits it.")
        if not rules.return_is_open(item):
            raise WorkflowError(
                f"You cannot return this {item.get_kind_display()} while it is {item.get_state_display().lower()}."
            )
        old = _values(item)
        before = item.state
        item.state = WorkItem.State.RETURNED
        item.save()
        _record(item, actor, AuditEvent.Action.RETURN, before, old, _values(item), note)
        return item


def approve(item, actor, note=""):
    with transaction.atomic():
        item = _lock(item)
        _require_full(item.school)
        if not access.can_review_work_item(actor, item):
            raise PermissionDenied
        if item.submitted_by_id == actor.pk:
            raise WorkflowError("You submitted this item, so you cannot approve it.")
        if not rules.needs_review(item):
            raise WorkflowError("Attendance is published when it is submitted. It does not need approval.")
        if item.state != WorkItem.State.SUBMITTED or item.superseded_at is not None:
            raise WorkflowError(
                f"You cannot approve this {item.get_kind_display()} while it is {item.get_state_display().lower()}."
            )
        now = timezone.now()
        old = _values(item)
        before = item.state
        item.approved_by = actor
        item.approved_at = now
        if rules.approve_also_publishes(item):
            # Timetable, or an attendance correction: approving publishes it.
            item.state = WorkItem.State.PUBLISHED
            item.published_by = actor
            item.published_at = now
            if rules.attendance_correction(item):
                extra = "Approving this correction publishes it."
            else:
                extra = "Approving a timetable publishes it."
        else:
            item.state = WorkItem.State.APPROVED
            extra = "Approved. Publishing is a separate step."
        # Supersede the previous live row before this one becomes published, so the
        # one-live unique constraint never sees two live versions of the same key.
        if item.state == WorkItem.State.PUBLISHED and item.supersedes_id:
            _release_predecessor(item, actor, now)
        item.save()
        _record(item, actor, AuditEvent.Action.APPROVE, before, old, _values(item), note or extra)
        if item.kind == rules.MARKS:
            from school.marks import recompute_report_cards_for_marks

            recompute_report_cards_for_marks(item)
        if item.kind == rules.REPORT_CARD:
            from school.marks import recompute_report_card

            recompute_report_card(item)
        if item.state == WorkItem.State.PUBLISHED and item.kind == rules.ATTENDANCE:
            from school.notify import on_attendance_published, run_notify_hook

            run_notify_hook("on_attendance_published", lambda: on_attendance_published(item))
        if item.kind == rules.TIMETABLE:
            _release_cover(item, actor)
        return item


def _release_cover(item, actor):
    from school.cover import release_stale_cover

    release_stale_cover(item.school, actor)


def publish_timetable_directly(item, actor):
    """Admin puts a class timetable live without a second approver.

    approve() still refuses the person who submitted the item. This is a separate,
    admin-only step, so a school with one admin can run its own timetable. The audit
    trail says that nobody else approved it, and approved_by stays empty.
    """
    return publish_timetables_together([item], actor)[0]


def publish_timetables_together(items, actor):
    """Publish several class timetables in one step, so a swap never leaves a teacher in two places."""
    from school.timetable import lock_school_timetables

    with transaction.atomic():
        lock_school_timetables(items[0].school)
        replaced = [item.supersedes_id for item in items if item.supersedes_id]
        done = [_publish_timetable(item, actor, replaced) for item in items]
        _release_cover(done[0], actor)
        return done


def _publish_timetable(item, actor, replaced):
    with transaction.atomic():
        item = _lock(item)
        _require_full(item.school)
        if item.kind != rules.TIMETABLE:
            raise WorkflowError("Only a timetable can be published this way.")
        if not access.can_publish_timetable_directly(actor, item):
            raise PermissionDenied
        own_waiting = item.state == WorkItem.State.SUBMITTED and item.submitted_by_id == actor.pk
        if item.superseded_at is not None or not (
            item.state in rules.OPEN_FOR_AUTHOR or own_waiting
        ):
            raise WorkflowError(
                f"You cannot publish this timetable while it is {item.get_state_display().lower()}."
            )
        _assert_timetable_ready_to_submit(item, replaced)
        now = timezone.now()
        old = _values(item)
        before = item.state
        if not own_waiting:
            item.submitted_by = actor
            item.submitted_at = now
        item.state = WorkItem.State.PUBLISHED
        item.published_by = actor
        item.published_at = now
        if item.supersedes_id:
            _release_predecessor(item, actor, now)
        item.save()
        _record(
            item,
            actor,
            AuditEvent.Action.PUBLISH,
            before,
            old,
            _values(item),
            "Published directly by the school admin. No second approver.",
        )
        return item


def publish(item, actor, publish_at=None):
    with transaction.atomic():
        item = _lock(item)
        _require_full(item.school)
        if not access.can_review_work_item(actor, item):
            raise PermissionDenied
        if item.kind in rules.APPROVE_ALSO_PUBLISHES:
            raise WorkflowError("A timetable is published when a coordinator approves it.")
        if item.kind not in rules.PUBLISH_SEPARATELY:
            raise WorkflowError("Attendance is published when it is submitted.")
        if item.state != WorkItem.State.APPROVED or item.superseded_at is not None:
            raise WorkflowError(
                f"Only an approved {item.get_kind_display().lower()} can be published. "
                f"This one is {item.get_state_display().lower()}."
            )
        now = timezone.now()
        publish_at = _aware(publish_at)
        if publish_at is not None and publish_at > now:
            old = _values(item)
            before = item.state
            item.publish_at = publish_at
            item.save(update_fields=["publish_at", "updated_at"])
            _record(
                item,
                actor,
                AuditEvent.Action.SCHEDULE,
                before,
                old,
                _values(item),
                "It will go live at the chosen time.",
            )
            return item
        old = _values(item)
        before = item.state
        if publish_at is None and item.publish_at and item.publish_at > now:
            item.publish_at = None
        elif publish_at is not None:
            item.publish_at = publish_at
        item.state = WorkItem.State.PUBLISHED
        item.published_by = actor
        item.published_at = now
        if item.supersedes_id:
            _release_predecessor(item, actor, now)
        item.save()
        _record(item, actor, AuditEvent.Action.PUBLISH, before, old, _values(item), "Published now.")
        if item.kind == rules.REPORT_CARD:
            from school.notify import on_report_card_published, run_notify_hook

            run_notify_hook("on_report_card_published", lambda: on_report_card_published(item))
        return item


def request_correction(item, actor, reason):
    reason = " ".join((reason or "").split())
    with transaction.atomic():
        item = _lock(item)
        _require_full(item.school)
        if not access.can_request_work_correction(actor, item):
            raise PermissionDenied
        if not reason:
            raise WorkflowError("A correction needs a reason.")
        now = timezone.now()
        if item.state != WorkItem.State.PUBLISHED or item.superseded_at is not None:
            raise WorkflowError("Only the live published version can be corrected.")
        if rules.within_attendance_edit_window(item, now):
            raise WorkflowError(
                "You can still edit this register until the cutoff. A correction is not needed yet."
            )
        if item.corrections.filter(state__in=rules.OPEN_CORRECTION).exists():
            raise WorkflowError("A correction is already in progress for this item.")
        # The requester owns the correction draft so they can edit and submit it
        # (including a class teacher correcting after an office direct correction).
        correction = WorkItem.objects.create(
            school=item.school,
            kind=item.kind,
            title=item.title,
            section=item.section,
            day=item.day,
            late_entry=item.late_entry,
            state=WorkItem.State.DRAFT,
            revision=item.revision + 1,
            supersedes=item,
            reason=reason,
            created_by=actor,
            due_at=item.due_at,
            content_type=item.content_type,
            object_id=item.object_id,
        )
        if item.kind == rules.ATTENDANCE:
            _copy_attendance_marks(item, correction)
        elif item.kind == rules.TIMETABLE:
            from school.timetable import copy_timetable_slots

            copy_timetable_slots(item, correction)
        elif item.kind == rules.MARKS:
            from school.marks import copy_mark_entries

            copy_mark_entries(item, correction)
        elif item.kind == rules.REPORT_CARD:
            _copy_report_card(item, correction)
        _record(
            correction,
            actor,
            AuditEvent.Action.CORRECTION,
            "",
            None,
            _values(correction),
            reason,
        )
        current = _values(item)
        _record(
            item,
            actor,
            AuditEvent.Action.CORRECTION,
            item.state,
            current,
            current,
            f"Correction opened. {reason}",
        )
        return correction


def publish_due_items(now=None):
    """Publish approved marks and report cards whose release time has passed.

    Called about once a minute by the notify_worker command. Schools that are
    not in full access are skipped. Each school is queried on its own.
    """
    from school.tenancy import tenant_context

    moment = now or timezone.now()
    today = timezone.localdate(moment)
    published = []
    for school in School.objects.order_by("pk"):
        if school.access_state(today) != School.Access.FULL:
            continue
        with tenant_context(school):
            published.extend(_publish_due_for_current_school(moment))
    return published


def _publish_due_for_current_school(moment):
    ids = list(
        WorkItem.objects.filter(
            kind__in=rules.PUBLISH_SEPARATELY,
            state=WorkItem.State.APPROVED,
            publish_at__isnull=False,
            publish_at__lte=moment,
            superseded_at__isnull=True,
        )
        .order_by("publish_at", "pk")
        .values_list("pk", flat=True)
    )
    published = []
    for pk in ids:
        with transaction.atomic():
            try:
                item = _lock(WorkItem(pk=pk))
            except WorkflowError:
                # The other run claimed the row and will publish it, or already did.
                continue
            if (
                item.state != WorkItem.State.APPROVED
                or item.publish_at is None
                or item.publish_at > moment
                or item.superseded_at is not None
            ):
                continue
            old = _values(item)
            before = item.state
            item.state = WorkItem.State.PUBLISHED
            item.published_by = None
            item.published_at = moment
            if item.supersedes_id:
                _release_predecessor(item, None, moment)
            item.save()
            _record(
                item,
                None,
                AuditEvent.Action.PUBLISH,
                before,
                old,
                _values(item),
                "Released because the chosen time has passed.",
            )
            if item.kind == rules.REPORT_CARD:
                from school.notify import on_report_card_published, run_notify_hook

                run_notify_hook(
                    "on_report_card_published", lambda: on_report_card_published(item)
                )
            published.append(item)
    return published


def actions_for(user, item, now=None):
    """Action keys the signed-in person may take on this item right now."""
    now = now or timezone.now()
    if not access.can_use_workflow(user) or user.school_id != item.school_id:
        return []
    if item.school.access_state() != School.Access.FULL:
        return []
    keys = []
    if access.can_edit_work_item(user, item) and rules.edit_is_open(item, now):
        keys.append("edit")
    if access.can_submit_work_item(user, item) and item.state in rules.OPEN_FOR_AUTHOR:
        # Draft and returned items, including an open attendance correction.
        if item.superseded_at is None:
            keys.append("submit")
    if access.can_review_work_item(user, item) and rules.return_is_open(item):
        keys.append("return")
    if access.can_review_work_item(user, item) and rules.approve_is_open(item, user):
        keys.append("approve")
    if access.can_review_work_item(user, item) and rules.publish_is_open(item):
        keys.append("publish")
    if access.can_request_work_correction(user, item) and rules.correction_is_open(item, now):
        if not item.corrections.filter(state__in=rules.OPEN_CORRECTION).exists():
            keys.append("correct")
    return keys


def edit_attendance_marks(item, actor, statuses):
    """Save student statuses on an attendance work item. Audits old and new per student."""
    from school.models import AttendanceMark, Student

    with transaction.atomic():
        item = _lock(item)
        _require_full(item.school)
        if item.kind != rules.ATTENDANCE:
            raise WorkflowError("Only an attendance register has student marks.")
        if not access.can_edit_work_item(actor, item):
            raise PermissionDenied
        now = timezone.now()
        if not rules.edit_is_open(item, now):
            if item.state == WorkItem.State.PUBLISHED and item.superseded_at is None:
                cutoff = rules.attendance_cutoff_for(item.school).strftime("%H:%M")
                raise WorkflowError(
                    f"This register is locked after the {cutoff} cutoff. Ask for a correction."
                )
            raise WorkflowError(
                "This register cannot be edited right now. Open a correction or ask the office."
            )
        allowed = set(AttendanceMark.Status.values)
        cleaned = {}
        for student_id, status in (statuses or {}).items():
            status = (status or "").strip()
            if status not in allowed:
                raise WorkflowError("Choose Present, Absent, Late, or On leave for every student.")
            cleaned[int(student_id)] = status
        students = list(
            Student.objects.filter(
                school=item.school,
                section_id=item.section_id,
                archived_at__isnull=True,
            ).order_by("pk")
        )
        if not students:
            raise WorkflowError("This section has no students yet.")
        missing = [s.pk for s in students if s.pk not in cleaned]
        if missing:
            raise WorkflowError("Choose a status for every student.")
        old_marks = {
            mark.student_id: mark.status
            for mark in AttendanceMark.objects.filter(work_item=item)
        }
        new_marks = {student.pk: cleaned[student.pk] for student in students}
        if old_marks == new_marks:
            raise WorkflowError("There is nothing to change.")
        for student in students:
            AttendanceMark.objects.update_or_create(
                school=item.school,
                work_item=item,
                student=student,
                defaults={"status": cleaned[student.pk]},
            )
        AttendanceMark.objects.filter(work_item=item).exclude(
            student_id__in=[s.pk for s in students]
        ).delete()
        before = item.state
        item.save(update_fields=["updated_at", "lock_version"])
        _record(
            item,
            actor,
            AuditEvent.Action.EDIT,
            before,
            {"marks": _marks_payload(old_marks, students)},
            {"marks": _marks_payload(new_marks, students)},
            "Attendance marks updated.",
        )
        return item


def record_late_arrival(item, actor, student, note=""):
    """Same-day Absent→Late on a live register, before late_arrival_until.

    Design: publish a new revision that copies marks and flips that one student
    to Late, then supersede the previous live register. The original submitted
    marks stay intact on the superseded row; audit events name who changed what.
    """
    from school.models import AttendanceMark, Student

    note = " ".join((note or "").split())
    with transaction.atomic():
        item = _lock(item)
        _require_full(item.school)
        if item.kind != rules.ATTENDANCE:
            raise WorkflowError("Only an attendance register can record a late arrival.")
        if item.state != WorkItem.State.PUBLISHED or item.superseded_at is not None:
            raise WorkflowError("Late arrival can only be recorded on today's live register.")
        if item.day != timezone.localdate():
            raise WorkflowError("Late arrival is only for today. Ask for a correction for another day.")
        now = timezone.now()
        if now >= rules.late_arrival_deadline(now, item.school):
            until = rules.late_arrival_until_for(item.school).strftime("%H:%M")
            raise WorkflowError(
                f"Late arrivals close at {until}. Ask for a correction to change this mark."
            )
        if rules.within_attendance_edit_window(item, now):
            raise WorkflowError(
                "You can still edit this register until the cutoff. Change the mark there instead."
            )
        if item.corrections.filter(state__in=rules.OPEN_CORRECTION).exists():
            raise WorkflowError("A correction is already in progress for this register.")
        # Class teacher, cover marker who submitted, or cover for this section today.
        if not _can_record_late_arrival(actor, item):
            raise PermissionDenied
        try:
            student_obj = Student.objects.get(
                pk=student.pk if hasattr(student, "pk") else int(student),
                school=item.school,
                section_id=item.section_id,
                archived_at__isnull=True,
            )
        except (Student.DoesNotExist, TypeError, ValueError) as exc:
            raise WorkflowError("Choose a student from this class.") from exc
        mark = AttendanceMark.objects.filter(work_item=item, student=student_obj).first()
        if mark is None or mark.status != AttendanceMark.Status.ABSENT:
            raise WorkflowError("Only a student marked Absent can be changed to Late this way.")
        students = list(
            Student.objects.filter(
                school=item.school,
                section_id=item.section_id,
                archived_at__isnull=True,
            ).order_by("pk")
        )
        old_marks = {
            m.student_id: m.status for m in AttendanceMark.objects.filter(work_item=item)
        }
        new_marks = dict(old_marks)
        new_marks[student_obj.pk] = AttendanceMark.Status.LATE
        label = f"Late arrival: {student_obj.full_name}"
        revision = WorkItem.objects.create(
            school=item.school,
            kind=item.kind,
            title=item.title,
            section=item.section,
            day=item.day,
            late_entry=item.late_entry,
            cover_for=item.cover_for,
            cover_reason=item.cover_reason,
            state=WorkItem.State.DRAFT,
            revision=item.revision + 1,
            supersedes=item,
            reason=f"{label}. {note}" if note else label,
            created_by=item.created_by,
            submitted_by=actor,
            submitted_at=now,
            edit_until=item.edit_until,
        )
        _copy_attendance_marks(item, revision)
        AttendanceMark.objects.filter(work_item=revision, student=student_obj).update(
            status=AttendanceMark.Status.LATE
        )
        audit_note = label
        if note:
            audit_note = f"{audit_note}. {note}"
        _record(
            revision,
            actor,
            AuditEvent.Action.CREATE,
            "",
            None,
            {
                **_values(revision),
                "marks": _marks_payload(new_marks, students),
            },
            audit_note,
        )
        _release_predecessor(revision, actor, now)
        revision.state = WorkItem.State.PUBLISHED
        revision.published_by = actor
        revision.published_at = now
        revision.save(
            update_fields=["state", "published_by", "published_at", "updated_at", "lock_version"]
        )
        _record(
            revision,
            actor,
            AuditEvent.Action.PUBLISH,
            WorkItem.State.DRAFT,
            {"marks": _marks_payload(old_marks, students)},
            {"marks": _marks_payload(new_marks, students)},
            audit_note,
        )
        return revision


def revise_attendance_for_leave(item, actor, student, new_status, reason):
    """Publish a superseding revision that sets or clears one student's mark for leave.

    ``new_status`` may be a normal mark, or ``None`` / ``""`` to remove the mark
    (restore "Not marked" on a leave-only register). Leave already has maker-checker
    on the leave request, so this revision publishes in one step.
    """
    from school.models import AttendanceMark, LEAVE_ONLY_REASON, Student, is_leave_only_register

    reason = " ".join((reason or "").split())
    if not reason:
        raise WorkflowError("A leave attendance change needs a reason.")
    clear_mark = new_status in (None, "")
    allowed = {
        AttendanceMark.Status.PRESENT,
        AttendanceMark.Status.ABSENT,
        AttendanceMark.Status.LATE,
        AttendanceMark.Status.ON_LEAVE,
    }
    if not clear_mark and new_status not in allowed:
        raise WorkflowError("Choose Present, Absent, Late, or On leave.")
    with transaction.atomic():
        item = _lock(item)
        _require_full(item.school)
        if item.kind != rules.ATTENDANCE:
            raise WorkflowError("Only an attendance register can be revised for leave.")
        if item.state != WorkItem.State.PUBLISHED or item.superseded_at is not None:
            raise WorkflowError("Only the live published register can be revised for leave.")
        if item.corrections.filter(state__in=rules.OPEN_CORRECTION).exists():
            raise WorkflowError("A correction is already in progress for this register.")
        if not access.can_request_work_correction(actor, item) and not access.can_review_work_item(
            actor, item
        ):
            raise PermissionDenied
        try:
            student_obj = Student.objects.get(
                pk=student.pk if hasattr(student, "pk") else int(student),
                school=item.school,
                section_id=item.section_id,
                archived_at__isnull=True,
            )
        except (Student.DoesNotExist, TypeError, ValueError) as exc:
            raise WorkflowError("Choose a student from this class.") from exc
        students = list(
            Student.objects.filter(
                school=item.school,
                section_id=item.section_id,
                archived_at__isnull=True,
            ).order_by("pk")
        )
        old_marks = {
            m.student_id: m.status for m in AttendanceMark.objects.filter(work_item=item)
        }
        if clear_mark:
            if student_obj.pk not in old_marks:
                return item
            new_marks = {sid: status for sid, status in old_marks.items() if sid != student_obj.pk}
        else:
            if old_marks.get(student_obj.pk) == new_status:
                return item
            new_marks = dict(old_marks)
            new_marks[student_obj.pk] = new_status
        now = timezone.now()
        # Preserve leave-only labelling when clearing back to unmarked on that register.
        revision_reason = reason[:500]
        if clear_mark and is_leave_only_register(item):
            revision_reason = (item.reason or LEAVE_ONLY_REASON)[:500]
        revision = WorkItem.objects.create(
            school=item.school,
            kind=item.kind,
            title=item.title,
            section=item.section,
            day=item.day,
            late_entry=item.late_entry,
            cover_for=item.cover_for,
            cover_reason=item.cover_reason,
            state=WorkItem.State.DRAFT,
            revision=item.revision + 1,
            supersedes=item,
            reason=revision_reason,
            created_by=item.created_by,
            submitted_by=actor,
            submitted_at=now,
            edit_until=item.edit_until,
        )
        _copy_attendance_marks(item, revision)
        if clear_mark:
            AttendanceMark.objects.filter(work_item=revision, student=student_obj).delete()
        else:
            AttendanceMark.objects.update_or_create(
                school=revision.school,
                work_item=revision,
                student=student_obj,
                defaults={"status": new_status},
            )
        _record(
            revision,
            actor,
            AuditEvent.Action.CREATE,
            "",
            None,
            {**_values(revision), "marks": _marks_payload(new_marks, students)},
            reason[:500],
        )
        _release_predecessor(revision, actor, now)
        revision.state = WorkItem.State.PUBLISHED
        revision.published_by = actor
        revision.published_at = now
        revision.save(
            update_fields=["state", "published_by", "published_at", "updated_at", "lock_version"]
        )
        _record(
            revision,
            actor,
            AuditEvent.Action.PUBLISH,
            WorkItem.State.DRAFT,
            {"marks": _marks_payload(old_marks, students)},
            {"marks": _marks_payload(new_marks, students)},
            reason[:500],
        )
        return revision


def apply_direct_correction(item, actor, statuses, reason):
    """Relaxed mode: coordinator/admin publish a correction without a second approver."""
    from school.models import AttendanceMark, Student

    reason = " ".join((reason or "").split())
    if not reason:
        raise WorkflowError("A direct correction needs a reason.")
    with transaction.atomic():
        item = _lock(item)
        _require_full(item.school)
        if not rules.is_relaxed_approval(item.school):
            raise WorkflowError(
                "This school uses strict approval. Ask for a correction that a second person can approve."
            )
        if not access.can_review_work_item(actor, item):
            raise PermissionDenied
        if item.kind != rules.ATTENDANCE:
            raise WorkflowError("Only an attendance register can be corrected this way.")
        if item.state != WorkItem.State.PUBLISHED or item.superseded_at is not None:
            raise WorkflowError("Only the live published register can be corrected directly.")
        now = timezone.now()
        if rules.within_attendance_edit_window(item, now):
            raise WorkflowError(
                "You can still edit this register until the cutoff. A correction is not needed yet."
            )
        if item.corrections.filter(state__in=rules.OPEN_CORRECTION).exists():
            raise WorkflowError("A correction is already in progress for this register.")
        allowed = set(AttendanceMark.Status.values)
        cleaned = {}
        for student_id, status in (statuses or {}).items():
            status = (status or "").strip()
            if status not in allowed:
                raise WorkflowError("Choose Present, Absent, Late, or On leave for every student.")
            cleaned[int(student_id)] = status
        students = list(
            Student.objects.filter(
                school=item.school,
                section_id=item.section_id,
                archived_at__isnull=True,
            ).order_by("pk")
        )
        if not students:
            raise WorkflowError("This section has no students yet.")
        missing = [s.pk for s in students if s.pk not in cleaned]
        if missing:
            raise WorkflowError("Choose a status for every student.")
        old_marks = {
            mark.student_id: mark.status
            for mark in AttendanceMark.objects.filter(work_item=item)
        }
        new_marks = {student.pk: cleaned[student.pk] for student in students}
        if old_marks == new_marks:
            raise WorkflowError("There is nothing to change.")
        label = "Direct correction, no second approver"
        revision = WorkItem.objects.create(
            school=item.school,
            kind=item.kind,
            title=item.title,
            section=item.section,
            day=item.day,
            late_entry=item.late_entry,
            cover_for=item.cover_for,
            cover_reason=item.cover_reason,
            state=WorkItem.State.DRAFT,
            revision=item.revision + 1,
            supersedes=item,
            reason=f"{label}. {reason}",
            created_by=actor,
            submitted_by=actor,
            submitted_at=now,
            approved_by=actor,
            approved_at=now,
            edit_until=item.edit_until,
        )
        for student in students:
            AttendanceMark.objects.create(
                school=item.school,
                work_item=revision,
                student=student,
                status=cleaned[student.pk],
            )
        _record(
            revision,
            actor,
            AuditEvent.Action.CORRECTION,
            "",
            {"marks": _marks_payload(old_marks, students)},
            {"marks": _marks_payload(new_marks, students)},
            f"{label}. {reason}",
        )
        current = _values(item)
        _record(
            item,
            actor,
            AuditEvent.Action.CORRECTION,
            item.state,
            current,
            current,
            f"{label}. {reason}",
        )
        _release_predecessor(revision, actor, now)
        revision.state = WorkItem.State.PUBLISHED
        revision.published_by = actor
        revision.published_at = now
        revision.save(
            update_fields=["state", "published_by", "published_at", "updated_at", "lock_version"]
        )
        _record(
            revision,
            actor,
            AuditEvent.Action.PUBLISH,
            WorkItem.State.DRAFT,
            {"marks": _marks_payload(old_marks, students)},
            {"marks": _marks_payload(new_marks, students)},
            f"{label}. {reason}",
        )
        return revision


def _can_record_late_arrival(actor, item):
    """Class teacher for the section, or the person who submitted a cover register."""
    from school.models import User

    if not actor.is_authenticated or actor.school_id != item.school_id:
        return False
    if item.section_id is None:
        return False
    if item.school.access_state() != item.school.Access.FULL:
        return False
    section = item.section
    if (
        actor.role == User.Role.TEACHER
        and section.class_teacher_id
        and section.class_teacher.user_id == actor.pk
    ):
        return True
    # Cover marker (office or teacher) who submitted this live cover register.
    return bool(item.is_cover and item.submitted_by_id == actor.pk)


def _copy_attendance_marks(source, target):
    from school.models import AttendanceMark

    rows = [
        AttendanceMark(
            school=target.school,
            work_item=target,
            student_id=mark.student_id,
            status=mark.status,
        )
        for mark in AttendanceMark.objects.filter(work_item=source)
    ]
    if rows:
        AttendanceMark.objects.bulk_create(rows)


def _marks_payload(status_by_student, students):
    return [
        {
            "student_id": student.pk,
            "name": student.full_name,
            "status": status_by_student.get(student.pk, ""),
        }
        for student in students
    ]


def _assert_every_student_marked(item):
    """A register cannot go live while a student has no mark."""
    from school.models import AttendanceMark, Student, is_leave_only_register

    if is_leave_only_register(item):
        # Opened by approving leave, before anyone took the register. Partial on purpose.
        return
    marked = AttendanceMark.objects.filter(work_item=item).values("student_id")
    left = (
        Student.objects.filter(
            school=item.school, section_id=item.section_id, archived_at__isnull=True
        )
        .exclude(pk__in=marked)
        .count()
    )
    if left:
        raise WorkflowError(
            f"{left} student{' has' if left == 1 else 's have'} no mark yet. "
            "Choose Present, Absent, Late, or On leave for every student."
        )


def _attendance_submit_mark_payloads(item):
    """Old = previous live marks, or Present defaults. New = marks on this item."""
    from school.models import AttendanceMark, Student

    students = list(
        Student.objects.filter(
            school=item.school,
            section_id=item.section_id,
            archived_at__isnull=True,
        ).order_by("pk")
    )
    submitted = {
        mark.student_id: mark.status for mark in AttendanceMark.objects.filter(work_item=item)
    }
    if item.supersedes_id:
        baseline = {
            mark.student_id: mark.status
            for mark in AttendanceMark.objects.filter(work_item_id=item.supersedes_id)
        }
    else:
        baseline = {student.pk: AttendanceMark.Status.PRESENT for student in students}
    return _marks_payload(baseline, students), _marks_payload(submitted, students)


def _release_predecessor(item, actor, when):
    if not item.supersedes_id:
        return
    previous = _lock(WorkItem(pk=item.supersedes_id))
    if previous.superseded_at is not None:
        return
    # The correction is live. Keep the original row and mark it superseded.
    old = _values(previous)
    before = previous.state
    previous.superseded_at = when
    previous.save(update_fields=["superseded_at", "updated_at"])
    _record(
        previous,
        actor,
        AuditEvent.Action.SUPERSEDED,
        before,
        old,
        _values(previous),
        "A correction was published. This copy is kept.",
    )


def _lock(item):
    """Lock the row, then claim it.

    select_for_update is honoured on PostgreSQL. SQLite drops that clause, so the
    version update is the check both databases share: only one caller can move
    the version from its current value.

    On SQLite, two deferred transactions that both SELECT (shared lock) and then
    both UPDATE (need reserved) deadlock and can both raise OperationalError.
    A no-op write first upgrades this transaction to a reserved lock so the other
    waiter blocks on that write instead of deadlocking.
    """
    from django.db import connection
    from django.db.models import F

    try:
        if connection.vendor == "sqlite":
            WorkItem.objects.filter(pk=item.pk).update(updated_at=F("updated_at"))
        locked = WorkItem.objects.select_for_update().get(pk=item.pk)
        claimed = WorkItem.objects.filter(pk=locked.pk, lock_version=locked.lock_version).update(
            lock_version=locked.lock_version + 1
        )
    except OperationalError:
        raise WorkflowError("Someone else just changed this item. Refresh the page and try again.")
    if claimed != 1:
        raise WorkflowError("Someone else just changed this item. Refresh the page and try again.")
    locked.lock_version += 1
    return locked


def _record(item, actor, action, state_before, old, new, note=""):
    AuditEvent.objects.create(
        school=item.school,
        item=item,
        actor=actor if getattr(actor, "pk", None) else None,
        action=action,
        state_before=state_before or "",
        state_after=item.state,
        note=note,
        old_value=old,
        new_value=new,
    )


def _values(item):
    return {
        "title": item.title,
        "state": item.state,
        "revision": item.revision,
        "reason": item.reason,
        "day": item.day.isoformat() if item.day else None,
        "late_entry": item.late_entry,
        "publish_at": _iso(item.publish_at),
        "edit_until": _iso(item.edit_until),
        "due_at": _iso(item.due_at),
        "superseded_at": _iso(item.superseded_at),
        "supersedes_id": item.supersedes_id,
    }


def _iso(value):
    if value is None:
        return None
    return timezone.localtime(value).strftime("%Y-%m-%d %H:%M")


def _aware(value):
    if value is None:
        return None
    if timezone.is_naive(value):
        return timezone.make_aware(value, timezone.get_current_timezone())
    return value


def _clean_title(title):
    title = " ".join(str(title or "").split())
    if not title:
        raise WorkflowError("Enter a title.")
    return title


def _assert_timetable_ready_to_submit(item, replaced=()):
    """Clash-check the draft grid against live and other pending versions before submit."""
    from school.timetable import validate_slot_batch

    if item.section_id is None:
        raise WorkflowError("A timetable needs a section.")
    entries = [
        {
            "weekday": slot.weekday,
            "period": slot.period,
            "subject": slot.subject,
            "teacher": slot.teacher,
        }
        for slot in item.timetable_slots.select_related("period", "subject", "teacher__user")
    ]
    if not entries:
        raise WorkflowError("Add at least one class period before submitting this timetable.")
    clashes = validate_slot_batch(
        item.school, item.section, entries, exclude_item=item, replaced=replaced
    )
    if clashes:
        raise WorkflowError(" ".join(clashes))


def _academic_marks_payload(item):
    from school.marks import _entry_payload

    return _entry_payload(item)


def _copy_report_card(source, target):
    from school.models import ReportCard

    source_card = getattr(source, "report_card", None)
    if source_card is None:
        return
    if ReportCard.objects.filter(work_item=target).exists():
        return
    ReportCard.objects.create(
        school=target.school,
        work_item=target,
        student_id=source_card.student_id,
        academic_year=source_card.academic_year,
        term=source_card.term,
        snapshot=source_card.snapshot,
    )
