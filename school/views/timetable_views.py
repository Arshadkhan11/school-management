"""Timetable screens. State changes go through workflow.services only."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from workflow import rules
from workflow.forms import ReturnForm
from workflow.models import WorkItem
from workflow.services import WorkflowError, approve, return_to_author, submit

from ..access import eligible_approvers, role_required
from ..attendance import school_today
from ..calendar import WEEKDAY_LABELS
from ..models import Period, Section, Subject, Teacher, TeacherSubject, User
from ..timetable import (
    all_periods,
    can_manage_timetable_setup,
    can_view_office_timetable,
    ensure_timetable_draft,
    grid_rows,
    live_timetable,
    open_timetable_for,
    pending_timetable_reviews,
    save_timetable_slots,
    section_week_slots,
    slots_by_key,
    teacher_week_slots,
    today_slots_for_section,
    today_slots_for_teacher,
    weekday_label,
    working_weekdays,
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
    rows = []
    for section in sections:
        live = live_timetable(section)
        open_item = open_timetable_for(section)
        rows.append({"section": section, "live": live, "open": open_item})
    return render(
        request,
        "school/timetable_hub.html",
        {
            "rows": rows,
            "period_count": Period.objects.filter(school=school).count(),
            "subject_count": Subject.objects.filter(school=school).count(),
            "pending_count": pending_timetable_reviews(school).count(),
            "can_setup": can_manage_timetable_setup(request.user),
        },
    )


def timetable_periods(request):
    if not can_manage_timetable_setup(request.user):
        raise PermissionDenied
    school = request.user.school
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "add":
                number = int(request.POST.get("number") or "0")
                name = " ".join((request.POST.get("name") or "").split())
                start = request.POST.get("start_time") or ""
                end = request.POST.get("end_time") or ""
                is_break = request.POST.get("is_break") == "1"
                if not name or not start or not end or number < 1:
                    raise WorkflowError("Enter number, name, start time, and end time.")
                Period.objects.create(
                    school=school,
                    number=number,
                    name=name,
                    start_time=start,
                    end_time=end,
                    is_break=is_break,
                )
                messages.success(request, f"Added {name}.")
            elif action == "delete":
                pk = int(request.POST.get("period") or "0")
                period = get_object_or_404(Period, pk=pk, school=school)
                if period.timetable_slots.exists():
                    raise WorkflowError("This period is used on a timetable. Remove those slots first.")
                period.delete()
                messages.success(request, "Period removed.")
        except (ValueError, TypeError):
            messages.error(request, "Check the period details and try again.")
        except WorkflowError as exc:
            messages.error(request, str(exc))
        except Exception:
            messages.error(request, "Could not save that period. Is the number already used?")
        return redirect("timetable_periods")
    return render(
        request,
        "school/timetable_periods.html",
        {"periods": all_periods(school)},
    )


timetable_periods = role_required(User.Role.ADMIN, User.Role.COORDINATOR)(timetable_periods)


def timetable_subjects(request):
    if not can_manage_timetable_setup(request.user):
        raise PermissionDenied
    school = request.user.school
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "add":
                name = " ".join((request.POST.get("name") or "").split())
                code = " ".join((request.POST.get("code") or "").split()).upper()
                if not name or not code:
                    raise WorkflowError("Enter a subject name and code.")
                Subject.objects.create(school=school, name=name, code=code)
                messages.success(request, f"Added {name}.")
            elif action == "delete":
                pk = int(request.POST.get("subject") or "0")
                subject = get_object_or_404(Subject, pk=pk, school=school)
                if subject.timetable_slots.exists():
                    raise WorkflowError("This subject is used on a timetable. Remove those slots first.")
                subject.delete()
                messages.success(request, "Subject removed.")
            elif action == "link":
                teacher = get_object_or_404(
                    Teacher, pk=int(request.POST.get("teacher") or 0), school=school, archived_at__isnull=True
                )
                subject = get_object_or_404(Subject, pk=int(request.POST.get("subject") or 0), school=school)
                TeacherSubject.objects.get_or_create(school=school, teacher=teacher, subject=subject)
                messages.success(request, f"{teacher.user.full_name} can teach {subject.name}.")
        except (ValueError, TypeError):
            messages.error(request, "Check the details and try again.")
        except WorkflowError as exc:
            messages.error(request, str(exc))
        except Exception:
            messages.error(request, "Could not save. Is that code already used?")
        return redirect("timetable_subjects")
    return render(
        request,
        "school/timetable_subjects.html",
        {
            "subjects": Subject.objects.filter(school=school),
            "teachers": Teacher.objects.filter(school=school, archived_at__isnull=True).select_related("user"),
            "links": TeacherSubject.objects.filter(school=school).select_related("teacher__user", "subject"),
        },
    )


timetable_subjects = role_required(User.Role.ADMIN, User.Role.COORDINATOR)(timetable_subjects)


def timetable_section(request, pk):
    if not can_manage_timetable_setup(request.user):
        raise PermissionDenied
    school = request.user.school
    section = get_object_or_404(Section, pk=pk, school=school, archived_at__isnull=True)
    periods = all_periods(school)
    assignable = [p for p in periods if not p.is_break]
    subjects = list(Subject.objects.filter(school=school))
    teachers = list(Teacher.objects.filter(school=school, archived_at__isnull=True).select_related("user"))
    weekdays = working_weekdays(school)

    if request.method == "POST":
        action = request.POST.get("action") or "save"
        try:
            item = ensure_timetable_draft(request.user, section)
            if action == "save" or action == "submit":
                entries = _parse_grid_post(request, section, assignable, subjects, teachers, weekdays)
                save_timetable_slots(item, request.user, entries)
                messages.success(request, "Timetable saved.")
                if action == "submit":
                    item = submit(item, request.user)
                    messages.success(request, "Timetable submitted for approval.")
                    return redirect("timetable")
            elif action == "open":
                ensure_timetable_draft(request.user, section, reason="Update timetable")
                messages.success(request, "Opened a draft to edit.")
        except WorkflowError as exc:
            messages.error(request, str(exc))
        return redirect("timetable_section", pk=section.pk)

    item = open_timetable_for(section) or live_timetable(section)
    keyed = slots_by_key(item) if item else {}
    return render(
        request,
        "school/timetable_section.html",
        {
            "section": section,
            "item": item,
            "periods": periods,
            "assignable": assignable,
            "subjects": subjects,
            "teachers": teachers,
            "weekdays": weekdays,
            "weekday_cols": [{"day": d, "label": weekday_label(d)} for d in weekdays],
            "rows": grid_rows(periods, weekdays, keyed),
            "can_edit": bool(
                item is None
                or (item.state in rules.OPEN_FOR_AUTHOR and item.superseded_at is None)
            ),
            "live": live_timetable(section),
        },
    )


timetable_section = role_required(User.Role.ADMIN, User.Role.COORDINATOR)(timetable_section)


def _parse_grid_post(request, section, assignable, subjects, teachers, weekdays):
    subject_by_id = {s.pk: s for s in subjects}
    teacher_by_id = {t.pk: t for t in teachers}
    period_by_id = {p.pk: p for p in assignable}
    entries = []
    for weekday in weekdays:
        for period in assignable:
            sub_key = f"subject_{weekday}_{period.pk}"
            tea_key = f"teacher_{weekday}_{period.pk}"
            sub_raw = request.POST.get(sub_key) or ""
            tea_raw = request.POST.get(tea_key) or ""
            if not sub_raw and not tea_raw:
                continue
            if not sub_raw or not tea_raw:
                raise WorkflowError(
                    f"Choose both a subject and a teacher for {period.name} on {weekday_label(weekday)}, "
                    "or leave both empty."
                )
            subject = subject_by_id.get(int(sub_raw))
            teacher = teacher_by_id.get(int(tea_raw))
            if subject is None or teacher is None:
                raise WorkflowError("Choose a subject and teacher from this school.")
            entries.append(
                {
                    "weekday": weekday,
                    "period": period_by_id[period.pk],
                    "subject": subject,
                    "teacher": teacher,
                }
            )
    return entries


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
                approve(item, request.user)
                messages.success(request, f"{item.section.label} timetable is now live.")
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
            "today_label": WEEKDAY_LABELS[today.weekday()],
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
