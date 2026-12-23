"""Timetable screens. State changes go through workflow.services only."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db.models import Prefetch
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from workflow import rules
from workflow.forms import ReturnForm
from workflow.models import AuditEvent, WorkItem
from workflow.services import (
    WorkflowError,
    approve,
    publish_timetable_directly,
    return_to_author,
    submit,
)

from ..access import eligible_approvers, role_required
from ..attendance import school_today
from ..calendar import WEEKDAY_LABELS
from ..cover import booked_count, upcoming_cover
from ..models import Period, Section, Subject, Teacher, TeacherSubject, User
from ..timetable import (
    all_periods,
    assignable_periods,
    busy_teachers,
    can_manage_timetable_setup,
    can_view_office_timetable,
    copy_day,
    grid_rows,
    live_timetable,
    open_timetable_for,
    pending_timetable_reviews,
    section_week_slots,
    set_lesson,
    slots_by_key,
    swap_choices,
    swap_lessons,
    teacher_week_slots,
    timetable_status,
    today_slots_for_section,
    today_slots_for_teacher,
    undo_unpublished_changes,
    weekday_label,
    working_weekdays,
)
from ..timetable_setup import (
    CLASS,
    KIND_CHOICES,
    add_subjects,
    current_subjects,
    parse_time,
    period_kind,
    plan_school_day,
    remove_subject,
    save_school_day,
    update_subject,
)


def timetable_home(request):
    role = request.user.role
    if role == User.Role.TEACHER:
        return redirect("timetable_mine")
    if role == User.Role.PARENT:
        return redirect("timetable_child")
    if role == User.Role.MANAGEMENT:
        return redirect("timetable_office")
    return _office_hub(request)


timetable_home = role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.TEACHER,
    User.Role.PARENT,
    User.Role.MANAGEMENT,
)(timetable_home)


def _office_hub(request):
    school = request.user.school
    sections = Section.objects.filter(school=school, archived_at__isnull=True)
    weekdays = working_weekdays(school)
    lessons_a_week = len(assignable_periods(school)) * len(weekdays)
    rows = []
    for section in sections:
        live = live_timetable(section)
        open_item = open_timetable_for(section)
        shown = open_item or live
        rows.append(
            {
                "section": section,
                "status": timetable_status(section, live, open_item),
                "filled": shown.timetable_slots.count() if shown else 0,
            }
        )
    return render(
        request,
        "school/timetable_hub.html",
        {
            "rows": rows,
            "lessons_a_week": lessons_a_week,
            "period_count": len(assignable_periods(school)),
            "subject_count": current_subjects(school).count(),
            "teacher_count": Teacher.objects.filter(school=school, archived_at__isnull=True).count(),
            "pending_count": pending_timetable_reviews(school).count(),
            "can_setup": can_manage_timetable_setup(request.user),
        },
    )


def _whole_number(value, default=0):
    try:
        return int((value or "").strip() or default)
    except ValueError:
        return -1


def _day_rows_from_post(post, periods):
    rows = []
    remove = post.get("remove") or ""
    for period in periods:
        if remove == str(period.pk):
            continue
        rows.append(
            {
                "period": period,
                "name": " ".join((post.get(f"name_{period.pk}") or "").split()),
                "kind": post.get(f"kind_{period.pk}") or "",
                "start": parse_time(post.get(f"start_{period.pk}")),
                "end": parse_time(post.get(f"end_{period.pk}")),
            }
        )
    new = {
        "period": None,
        "name": " ".join((post.get("name_new") or "").split()),
        "kind": post.get("kind_new") or CLASS,
        "start": parse_time(post.get("start_new")),
        "end": parse_time(post.get("end_new")),
    }
    if new["name"] or new["start"] or new["end"]:
        rows.append(new)
    else:
        new = None
    return rows, new


PLAN_FIELDS = (
    ("classes", 8),
    ("minutes", 40),
    ("tea_after", 2),
    ("tea_minutes", 15),
    ("lunch_after", 5),
    ("lunch_minutes", 30),
)


def timetable_periods(request):
    """The school day: class timings, tea break and lunch break. Shared by every class."""
    if not can_manage_timetable_setup(request.user):
        raise PermissionDenied
    school = request.user.school
    periods = all_periods(school)
    plan = {"first_start": "08:00", **dict(PLAN_FIELDS)}
    error = ""
    rows = [
        {
            "period": p,
            "name": p.name,
            "kind": period_kind(p),
            "start": p.start_time,
            "end": p.end_time,
        }
        for p in periods
    ]
    new_row = None
    if request.method == "POST":
        action = request.POST.get("action") or "save"
        try:
            if action == "plan":
                plan = {key: request.POST.get(key, "") for key in plan}
                if periods:
                    raise WorkflowError("The school day is already set. Change the rows below instead.")
                numbers = {key: _whole_number(plan[key]) for key, _default in PLAN_FIELDS}
                if min(numbers.values()) < 0:
                    raise WorkflowError("Use whole numbers for classes and minutes.")
                save_school_day(
                    school,
                    request.user,
                    plan_school_day(first_start=parse_time(plan["first_start"]), **numbers),
                )
                messages.success(request, "School day created. Change any row below if you need to.")
            else:
                rows, new_row = _day_rows_from_post(request.POST, periods)
                save_school_day(school, request.user, rows)
                messages.success(request, "School day saved. Every class now uses these timings.")
        except WorkflowError as exc:
            # Fall through and show the page again with what was typed.
            error = str(exc)
        else:
            return redirect("timetable_periods")
        if new_row is not None:
            rows = [row for row in rows if row["period"] is not None]
    return render(
        request,
        "school/timetable_periods.html",
        {
            "rows": rows,
            "new_row": new_row,
            "kinds": KIND_CHOICES,
            "plan": plan,
            "error": error,
        },
    )


timetable_periods = role_required(User.Role.ADMIN, User.Role.COORDINATOR)(timetable_periods)


def timetable_subjects(request):
    if not can_manage_timetable_setup(request.user):
        raise PermissionDenied
    school = request.user.school
    error = ""
    typed = ""
    if request.method == "POST":
        typed = request.POST.get("names") or ""
        try:
            added = add_subjects(school, typed.replace(",", "\n").splitlines())
        except WorkflowError as exc:
            error = str(exc)
        else:
            messages.success(request, f"Added {', '.join(subject.name for subject in added)}.")
            return redirect("timetable_subjects")
    subjects = current_subjects(school).prefetch_related(
        Prefetch(
            "teacher_links",
            queryset=TeacherSubject.objects.filter(
                teacher__archived_at__isnull=True
            ).select_related("teacher__user"),
        )
    )
    return render(
        request,
        "school/timetable_subjects.html",
        {"subjects": subjects, "error": error, "typed": typed},
    )


timetable_subjects = role_required(User.Role.ADMIN, User.Role.COORDINATOR)(timetable_subjects)


def timetable_subject_edit(request, pk):
    if not can_manage_timetable_setup(request.user):
        raise PermissionDenied
    school = request.user.school
    subject = get_object_or_404(Subject, pk=pk, school=school, archived_at__isnull=True)
    error = ""
    name, code = subject.name, subject.code
    ticked = set(subject.teacher_links.values_list("teacher_id", flat=True))
    if request.method == "POST":
        try:
            if request.POST.get("action") == "remove":
                remove_subject(subject)
                messages.success(request, f"{subject.name} was removed from the list.")
                return redirect("timetable_subjects")
            name = request.POST.get("name") or ""
            code = request.POST.get("code") or ""
            ticked = {int(v) for v in request.POST.getlist("teachers") if v.isdigit()}
            update_subject(subject, name=name, code=code, teacher_ids=ticked)
        except WorkflowError as exc:
            error = str(exc)
        else:
            messages.success(request, f"{subject.name} was saved.")
            return redirect("timetable_subjects")
    teachers = Teacher.objects.filter(school=school, archived_at__isnull=True).select_related("user")
    return render(
        request,
        "school/timetable_subject_edit.html",
        {
            "subject": subject,
            "name": name,
            "code": code,
            "error": error,
            "teachers": [{"teacher": t, "ticked": t.pk in ticked} for t in teachers],
        },
    )


timetable_subject_edit = role_required(User.Role.ADMIN, User.Role.COORDINATOR)(timetable_subject_edit)


def _board_context(request, section, *, day=None, notice="", notice_tone="success"):
    """Everything the class timetable page needs. `day` is the day shown first on a phone."""
    school = section.school
    weekdays = working_weekdays(school)
    periods = all_periods(school)
    live = live_timetable(section)
    open_item = open_timetable_for(section)
    item = open_item or live
    can_edit = open_item is None or open_item.state in rules.OPEN_FOR_AUTHOR
    keyed = slots_by_key(item) if item else {}
    rows = grid_rows(periods, weekdays, keyed)
    status = timetable_status(section, live, open_item)
    is_admin = request.user.role == User.Role.ADMIN
    own_waiting = status["code"] == "waiting" and open_item.submitted_by_id == request.user.pk
    returned_note = ""
    if open_item is not None and open_item.state == WorkItem.State.RETURNED:
        event = open_item.events.filter(action=AuditEvent.Action.RETURN).order_by("-pk").first()
        returned_note = event.note if event else ""
    today = school_today().weekday()
    if day not in weekdays:
        day = today if today in weekdays else (weekdays[0] if weekdays else None)
    lessons = [p for p in periods if not p.is_break]
    return {
        "section": section,
        "item": item,
        "live": live,
        "status": status,
        "rows": rows,
        "periods": periods,
        "has_lessons": bool(lessons),
        "has_subjects": current_subjects(school).exists(),
        "weekday_cols": [{"day": d, "label": weekday_label(d)} for d in weekdays],
        "first_day": day,
        "can_edit": can_edit,
        "filled": sum(1 for row in rows for cell in row["cells"] if cell["slot"]),
        "total": len(lessons) * len(weekdays),
        "is_admin": is_admin,
        "can_publish": status["code"] in ("draft", "changes") or (own_waiting and is_admin),
        "own_waiting": own_waiting,
        "returned_note": returned_note,
        "notice": notice,
        "notice_tone": notice_tone,
    }


def _editor_context(section, weekday, period, *, actor, data=None, error=""):
    """One lesson's form. `data` carries what was already chosen, so nothing is lost."""
    school = section.school
    item = open_timetable_for(section) or live_timetable(section)
    keyed = slots_by_key(item) if item else {}
    slot = keyed.get((weekday, period.pk))
    is_live = live_timetable(section) is not None
    # A swap in a published timetable goes live at once, so only the admin is offered it.
    can_swap = actor.role == User.Role.ADMIN or not is_live
    if data is not None:
        subject_id = _whole_number(data.get("subject"))
        teacher_id = _whole_number(data.get("teacher"))
        also = {int(v) for v in data.getlist("also") if v.isdigit()}
    else:
        subject_id = slot.subject_id if slot else 0
        teacher_id = slot.teacher_id if slot else 0
        also = set()
    subjects = list(current_subjects(school))
    subject = next((s for s in subjects if s.pk == subject_id), None)
    busy = busy_teachers(school, weekday=weekday, period=period, section=section)
    linked = set()
    if subject is not None:
        linked = set(
            TeacherSubject.objects.filter(school=school, subject=subject).values_list(
                "teacher_id", flat=True
            )
        )
    teaches, others, taken = [], [], []
    for teacher in Teacher.objects.filter(school=school, archived_at__isnull=True).select_related(
        "user"
    ).order_by("user__full_name", "pk"):
        row = {"teacher": teacher, "selected": teacher.pk == teacher_id}
        if teacher.pk in busy:
            taken.append({**row, "where": busy[teacher.pk]})
        elif teacher.pk in linked:
            teaches.append(row)
        else:
            others.append(row)
    return {
        "section": section,
        "weekday": weekday,
        "weekday_name": weekday_label(weekday),
        "period": period,
        "slot": slot,
        "subjects": subjects,
        "subject": subject,
        "subject_id": subject_id,
        "teaches": teaches,
        "others": others,
        "taken": taken,
        "other_days": [
            {
                "day": d,
                "label": weekday_label(d),
                "ticked": d in also,
                "now": keyed.get((d, period.pk)),
            }
            for d in working_weekdays(school)
            if d != weekday
        ],
        "error": error,
        "swaps": swap_choices(section, slot) if slot and can_swap else [],
        "swap_is_live": is_live,
    }


def _released_note(school, before):
    """Tell the office when a timetable change cancelled substitutes it had booked."""
    released = before - booked_count(school)
    if released <= 0:
        return ""
    return (
        f" {released} substitute booking{'' if released == 1 else 's'} no longer matched the timetable, "
        "so the teacher was told they are not needed. Check Substitutions."
    )


def _editable_section(request, pk):
    if not can_manage_timetable_setup(request.user):
        raise PermissionDenied
    return get_object_or_404(
        Section, pk=pk, school=request.user.school, archived_at__isnull=True
    )


def timetable_section(request, pk):
    """A class timetable. Lessons are edited one at a time through timetable_lesson."""
    section = _editable_section(request, pk)
    if request.method == "POST":
        action = request.POST.get("action") or ""
        try:
            if action == "publish":
                item = open_timetable_for(section)
                if item is None:
                    raise WorkflowError("There are no changes to publish.")
                booked = booked_count(section.school)
                publish_timetable_directly(item, request.user)
                messages.success(
                    request,
                    f"{section.label} timetable is published. Teachers and parents can see it."
                    + _released_note(section.school, booked),
                )
                return redirect("timetable")
            if action == "submit":
                item = open_timetable_for(section)
                if item is None:
                    raise WorkflowError("There are no changes to send.")
                submit(item, request.user)
                messages.success(request, f"{section.label} timetable was sent for approval.")
                return redirect("timetable")
            if action == "undo":
                undo_unpublished_changes(section, request.user)
                messages.success(request, "Your unpublished changes were undone.")
            elif action == "copy_day":
                weekdays = working_weekdays(section.school)
                from_day = _whole_number(request.POST.get("from_day"), -1)
                to_days = [d for d in weekdays if str(d) in request.POST.getlist("to_day")]
                if from_day not in weekdays:
                    raise WorkflowError("Choose the day to copy from.")
                skipped = copy_day(section, request.user, from_day=from_day, to_days=to_days)
                names = ", ".join(weekday_label(d) for d in to_days if d != from_day)
                messages.success(request, f"{weekday_label(from_day)} was copied to {names}.")
                if skipped:
                    messages.warning(
                        request,
                        "These lessons were left free because the teacher is busy: " + " ".join(skipped),
                    )
            else:
                raise WorkflowError("That action is not available.")
        except WorkflowError as exc:
            messages.error(request, str(exc))
        return redirect("timetable_section", pk=section.pk)
    return render(request, "school/timetable_section.html", _board_context(request, section))


timetable_section = role_required(User.Role.ADMIN, User.Role.COORDINATOR)(timetable_section)


def _next_lesson(school, weekday, period):
    """The class after this one: later the same day, else the first class of the next day."""
    lessons = assignable_periods(school)
    days = working_weekdays(school)
    order = [(d, p) for d in days for p in lessons]
    here = next((i for i, (d, p) in enumerate(order) if d == weekday and p.pk == period.pk), None)
    if here is None or here + 1 >= len(order):
        return None
    return order[here + 1]


def timetable_lesson(request, pk, weekday, period_pk):
    """Edit one lesson. Works as a panel inside the timetable (HTMX) or as a full page."""
    section = _editable_section(request, pk)
    school = section.school
    period = get_object_or_404(
        Period, pk=period_pk, school=school, is_break=False, archived_at__isnull=True
    )
    if weekday not in working_weekdays(school):
        raise Http404
    in_panel = bool(request.headers.get("HX-Request"))

    def show_board(day, notice="", tone="success", editor=None):
        context = _board_context(request, section, day=day, notice=notice, notice_tone=tone)
        if editor is not None:
            context.update(_editor_context(section, *editor, actor=request.user))
            context["editor_open"] = True
        template = "school/_timetable_board.html" if in_panel else "school/timetable_section.html"
        return render(request, template, context)

    if request.method == "GET":
        data = request.GET if "subject" in request.GET else None
        editor = _editor_context(section, weekday, period, actor=request.user, data=data)
        if in_panel:
            return render(request, "school/_timetable_lesson.html", editor)
        return render(
            request,
            "school/timetable_section.html",
            {**_board_context(request, section, day=weekday), **editor, "editor_open": True},
        )

    action = request.POST.get("action") or "save"
    also = {int(v) for v in request.POST.getlist("also") if v.isdigit()}
    days = [d for d in working_weekdays(school) if d == weekday or d in also]
    try:
        if action == "clear":
            set_lesson(section, request.user, weekdays=[weekday], period=period)
            notice = f"{period.name} on {weekday_label(weekday)} is now free."
        elif action == "swap":
            if not _whole_number(request.POST.get("swap_with")):
                raise WorkflowError("Choose the lesson to swap with.")
            booked = booked_count(school)
            done = swap_lessons(
                section,
                request.user,
                slot_id=_whole_number(request.POST.get("slot")),
                other_slot_id=_whole_number(request.POST.get("swap_with")),
                every_day=request.POST.get("swap_every_day") == "1",
            )
            when = ", ".join(weekday_label(d) for d in done["days"])
            notice = f"Swapped with {done['other'].label}: {period.name}, {when}."
            if done["published"]:
                notice += f" Published for {' and '.join(s.label for s in done['published'])}."
                notice += _released_note(school, booked)
        else:
            subject = current_subjects(school).filter(
                pk=_whole_number(request.POST.get("subject"))
            ).first()
            teacher = Teacher.objects.filter(
                school=school,
                archived_at__isnull=True,
                pk=_whole_number(request.POST.get("teacher")),
            ).first()
            if subject is None and teacher is None:
                raise WorkflowError("Choose a subject and a teacher, or use Make free.")
            if subject is None:
                raise WorkflowError("Choose a subject.")
            if teacher is None:
                raise WorkflowError(f"Choose a teacher for {subject.name}.")
            set_lesson(
                section, request.user, weekdays=days, period=period, subject=subject, teacher=teacher
            )
            when = ", ".join(weekday_label(d) for d in days)
            notice = f"Saved {subject.name} with {teacher.user.full_name}: {period.name}, {when}."
    except WorkflowError as exc:
        editor = _editor_context(
            section, weekday, period, actor=request.user, data=request.POST, error=str(exc)
        )
        if in_panel:
            response = render(request, "school/_timetable_lesson.html", editor)
            response["HX-Retarget"] = "#tt-editor"
            response["HX-Reswap"] = "innerHTML"
            return response
        return render(
            request,
            "school/timetable_section.html",
            {**_board_context(request, section, day=weekday), **editor, "editor_open": True},
        )
    following = _next_lesson(school, weekday, period) if action == "save_next" else None
    if in_panel:
        return show_board(following[0] if following else weekday, notice, editor=following)
    messages.success(request, notice)
    if following:
        return redirect("timetable_lesson", pk=section.pk, weekday=following[0], period_pk=following[1].pk)
    return redirect("timetable_section", pk=section.pk)


timetable_lesson = role_required(User.Role.ADMIN, User.Role.COORDINATOR)(timetable_lesson)


def timetable_review(request):
    school = request.user.school
    if request.user.role not in (User.Role.ADMIN, User.Role.COORDINATOR):
        raise PermissionDenied
    if request.method == "POST":
        item = get_object_or_404(
            WorkItem,
            pk=int(request.POST.get("item") or 0),
            school=school,
            kind=WorkItem.Kind.TIMETABLE,
        )
        action = request.POST.get("action")
        try:
            if action == "approve":
                booked = booked_count(school)
                approve(item, request.user)
                messages.success(
                    request,
                    f"{item.section.label} timetable is published." + _released_note(school, booked),
                )
            elif action == "publish":
                booked = booked_count(school)
                publish_timetable_directly(item, request.user)
                messages.success(
                    request,
                    f"{item.section.label} timetable is published." + _released_note(school, booked),
                )
            elif action == "return":
                form = ReturnForm(request.POST)
                if not form.is_valid():
                    raise WorkflowError("Say why you are returning this timetable.")
                return_to_author(item, request.user, form.cleaned_data["note"])
                messages.success(request, "Returned to the author.")
        except (WorkflowError, PermissionDenied) as exc:
            messages.error(request, str(exc))
        return redirect("timetable_review")

    rows = []
    for item in pending_timetable_reviews(school):
        can_approve = rules.approve_is_open(item, request.user) and request.user.role in (
            User.Role.ADMIN,
            User.Role.COORDINATOR,
        )
        rows.append(
            {
                "item": item,
                "can_approve": can_approve,
                "is_own_request": item.submitted_by_id == request.user.pk,
                "can_publish_own": item.submitted_by_id == request.user.pk
                and request.user.role == User.Role.ADMIN,
                "no_eligible_approver": eligible_approvers(item).count() == 0,
                "return_form": ReturnForm(prefix=f"r{item.pk}"),
                "slot_count": item.timetable_slots.count(),
            }
        )
    return render(request, "school/timetable_review.html", {"rows": rows})


timetable_review = role_required(User.Role.ADMIN, User.Role.COORDINATOR)(timetable_review)


def timetable_mine(request):
    teacher = getattr(request.user, "teacher_profile", None)
    if teacher is None:
        raise PermissionDenied
    today = school_today()
    weekdays = working_weekdays(request.user.school)
    periods = all_periods(request.user.school)
    slots = teacher_week_slots(teacher, weekdays=weekdays)
    keyed = {(s.weekday, s.period_id): s for s in slots}
    today_view = today_slots_for_teacher(teacher, today)
    return render(
        request,
        "school/timetable_mine.html",
        {
            "teacher": teacher,
            "weekdays": weekdays,
            "weekday_cols": [{"day": d, "label": weekday_label(d)} for d in weekdays],
            "periods": periods,
            "slots": slots,
            "rows": grid_rows(periods, weekdays, keyed),
            "today": today,
            "today_view": today_view,
            "upcoming_cover": upcoming_cover(teacher),
            "today_label": WEEKDAY_LABELS[today.weekday()],
            "first_day": today.weekday() if today.weekday() in weekdays else next(iter(weekdays), None),
        },
    )


timetable_mine = role_required(User.Role.TEACHER)(timetable_mine)


def timetable_child(request):
    links = (
        request.user.child_links.filter(student__archived_at__isnull=True)
        .select_related("student__section")
        .order_by("student__full_name")
    )
    child_id = request.GET.get("child")
    chosen = None
    if child_id:
        for link in links:
            if str(link.student_id) == str(child_id):
                chosen = link.student
                break
        if chosen is None:
            # Asking for a child that is not linked to this parent is not found.
            raise Http404
    elif links:
        chosen = links[0].student
    slots, item = ([], None)
    today_view = None
    today = school_today()
    weekdays = working_weekdays(request.user.school)
    periods = all_periods(request.user.school)
    keyed = {}
    if chosen is not None:
        slots, item = section_week_slots(chosen.section)
        keyed = {(s.weekday, s.period_id): s for s in slots}
        today_view = today_slots_for_section(chosen.section, today)
    return render(
        request,
        "school/timetable_child.html",
        {
            "links": links,
            "child": chosen,
            "item": item,
            "slots": slots,
            "rows": grid_rows(periods, weekdays, keyed),
            "weekdays": weekdays,
            "weekday_cols": [{"day": d, "label": weekday_label(d)} for d in weekdays],
            "periods": periods,
            "today_view": today_view,
            "today": today,
            "today_label": WEEKDAY_LABELS[today.weekday()],
            "first_day": today.weekday() if today.weekday() in weekdays else next(iter(weekdays), None),
        },
    )


timetable_child = role_required(User.Role.PARENT)(timetable_child)


def timetable_office(request):
    if not can_view_office_timetable(request.user):
        raise PermissionDenied
    school = request.user.school
    sections = Section.objects.filter(school=school, archived_at__isnull=True)
    teachers = Teacher.objects.filter(school=school, archived_at__isnull=True).select_related("user")
    return render(
        request,
        "school/timetable_office.html",
        {"sections": sections, "teachers": teachers},
    )


timetable_office = role_required(
    User.Role.ADMIN, User.Role.COORDINATOR, User.Role.MANAGEMENT
)(timetable_office)


def timetable_print_class(request, pk):
    if not can_view_office_timetable(request.user):
        raise PermissionDenied
    section = get_object_or_404(Section, pk=pk, school=request.user.school)
    slots, item = section_week_slots(section)
    weekdays = working_weekdays(request.user.school)
    periods = all_periods(request.user.school)
    keyed = {(s.weekday, s.period_id): s for s in slots}
    return render(
        request,
        "school/timetable_print_class.html",
        {
            "section": section,
            "item": item,
            "periods": periods,
            "weekdays": weekdays,
            "weekday_cols": [{"day": d, "label": weekday_label(d)} for d in weekdays],
            "rows": grid_rows(periods, weekdays, keyed),
            "print": True,
        },
    )


timetable_print_class = role_required(
    User.Role.ADMIN, User.Role.COORDINATOR, User.Role.MANAGEMENT
)(timetable_print_class)


def timetable_print_teacher(request, pk):
    if not can_view_office_timetable(request.user):
        raise PermissionDenied
    teacher = get_object_or_404(
        Teacher.objects.select_related("user"), pk=pk, school=request.user.school
    )
    weekdays = working_weekdays(request.user.school)
    periods = all_periods(request.user.school)
    slots = teacher_week_slots(teacher, weekdays=weekdays)
    keyed = {(s.weekday, s.period_id): s for s in slots}
    return render(
        request,
        "school/timetable_print_teacher.html",
        {
            "teacher": teacher,
            "periods": periods,
            "weekdays": weekdays,
            "weekday_cols": [{"day": d, "label": weekday_label(d)} for d in weekdays],
            "slots": slots,
            "rows": grid_rows(periods, weekdays, keyed),
            "print": True,
        },
    )


timetable_print_teacher = role_required(
    User.Role.ADMIN, User.Role.COORDINATOR, User.Role.MANAGEMENT
)(timetable_print_teacher)
