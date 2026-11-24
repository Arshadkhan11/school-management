"""How each kind of work moves. Change this file when a kind should behave differently.

Attendance goes live as soon as it is submitted. The author may still edit it
until the cutoff time that same day. After that, the only change is a correction.

A timetable is published by approving it. There is no separate publish step.

Marks and report cards are approved first. Publishing is a later step, either
immediately or at publish_at. Nothing here runs on a schedule.
"""

from datetime import time

from django.db import models
from django.utils import timezone


class Kind(models.TextChoices):
    """Every kind the workflow knows. Add one here, and put it in exactly one behaviour set below."""

    ATTENDANCE = "attendance", "Attendance"
    TIMETABLE = "timetable", "Timetable"
    MARKS = "marks", "Marks"
    REPORT_CARD = "report_card", "Report card"


ATTENDANCE = Kind.ATTENDANCE
TIMETABLE = Kind.TIMETABLE
MARKS = Kind.MARKS
REPORT_CARD = Kind.REPORT_CARD

DRAFT = "draft"
SUBMITTED = "submitted"
RETURNED = "returned"
APPROVED = "approved"
PUBLISHED = "published"

# Author can still edit these. Submitted work waits for a reviewer.
OPEN_FOR_AUTHOR = {DRAFT, RETURNED}

# A correction that is not yet the live version.
OPEN_CORRECTION = {DRAFT, SUBMITTED, RETURNED, APPROVED}

LIVE_ON_SUBMIT = {ATTENDANCE}
APPROVE_ALSO_PUBLISHES = {TIMETABLE}
PUBLISH_SEPARATELY = {MARKS, REPORT_CARD}
NEEDS_APPROVAL = APPROVE_ALSO_PUBLISHES | PUBLISH_SEPARATELY
ALL_KINDS = LIVE_ON_SUBMIT | NEEDS_APPROVAL

# Local time on the day the register is submitted. Not a separate setting screen.
ATTENDANCE_EDIT_CUTOFF = time(11, 0)


LATE_ARRIVAL_UNTIL = time(14, 0)


def attendance_cutoff_for(school):
    """The school's own cutoff, or 11:00 when that school has no settings row yet."""
    if school is None:
        return ATTENDANCE_EDIT_CUTOFF
    from school.models import SchoolSettings

    row = SchoolSettings.objects.filter(school=school).only("attendance_edit_cutoff").first()
    if row is None or row.attendance_edit_cutoff is None:
        return ATTENDANCE_EDIT_CUTOFF
    return row.attendance_edit_cutoff


def late_arrival_until_for(school):
    """Latest local time same-day Absent→Late is allowed without a full correction."""
    if school is None:
        return LATE_ARRIVAL_UNTIL
    from school.models import SchoolSettings

    row = SchoolSettings.objects.filter(school=school).only("late_arrival_until").first()
    if row is None or row.late_arrival_until is None:
        return LATE_ARRIVAL_UNTIL
    return row.late_arrival_until


def approval_mode_for(school):
    from school.models import SchoolSettings

    row = SchoolSettings.objects.filter(school=school).only("approval_mode").first()
    if row is None:
        return SchoolSettings.ApprovalMode.STRICT
    return row.approval_mode or SchoolSettings.ApprovalMode.STRICT


def is_relaxed_approval(school):
    from school.models import SchoolSettings

    return approval_mode_for(school) == SchoolSettings.ApprovalMode.RELAXED


def attendance_edit_deadline(moment, school=None):
    local = timezone.localtime(moment)
    cutoff = attendance_cutoff_for(school)
    return local.replace(hour=cutoff.hour, minute=cutoff.minute, second=0, microsecond=0)


def late_arrival_deadline(moment, school=None):
    local = timezone.localtime(moment)
    until = late_arrival_until_for(school)
    return local.replace(hour=until.hour, minute=until.minute, second=0, microsecond=0)


def within_attendance_edit_window(item, now):
    if item.kind != ATTENDANCE or item.edit_until is None:
        return False
    if item.state != PUBLISHED or item.superseded_at is not None:
        return False
    return now < item.edit_until


def edit_is_open(item, now):
    if item.superseded_at is not None:
        return False
    if item.state in OPEN_FOR_AUTHOR:
        return True
    return within_attendance_edit_window(item, now)


def attendance_correction(item):
    """A correction of a live register waits for a reviewer. The first submit does not."""
    return item.kind == ATTENDANCE and item.supersedes_id is not None


def live_on_submit(item):
    """First attendance submit goes live. A correction does not."""
    return item.kind in LIVE_ON_SUBMIT and item.supersedes_id is None


def needs_review(item):
    return item.kind in NEEDS_APPROVAL or attendance_correction(item)


def approve_also_publishes(item):
    return item.kind in APPROVE_ALSO_PUBLISHES or attendance_correction(item)


def return_is_open(item):
    return needs_review(item) and item.state == SUBMITTED and item.superseded_at is None


def approve_is_open(item, user):
    if not needs_review(item) or item.state != SUBMITTED or item.superseded_at is not None:
        return False
    # The person who submitted it cannot approve it.
    if item.submitted_by_id is None or item.submitted_by_id == user.pk:
        return False
    return True


def publish_is_open(item):
    return item.kind in PUBLISH_SEPARATELY and item.state == APPROVED and item.superseded_at is None


def correction_is_open(item, now):
    if item.state != PUBLISHED or item.superseded_at is not None:
        return False
    # While the register can still be edited, a correction would be a second copy.
    if within_attendance_edit_window(item, now):
        return False
    return True
