"""Marks and report-card screens. State changes go through workflow.services."""

import csv
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from workflow.forms import CorrectionForm, ReturnForm
from workflow.models import WorkItem
from workflow.services import (
    WorkflowError,
    approve,
    publish,
    request_correction,
    return_to_author,
    submit,
)

from ..access import eligible_approvers, role_required
from ..marks import (
    active_grade_scale,
    can_enter_co_scholastic,
    can_enter_marks,
    can_manage_marks_setup,
    can_release_report_cards,
    class_marks_summary,
    class_result_rows,
    ensure_default_grade_scale,
    ensure_marks_draft,
    ensure_report_card_draft,
    live_report_card,
    max_marks_for,
    open_marks_sheet,
    pending_marks_reviews,
    parents_may_see_report_cards,
    save_co_scholastic,
    save_mark_entries,
    students_without_marks,
    set_release_schedule,
    teacher_mark_assignments,
    visible_report_cards_for_parent,
)
from ..models import (
    CoScholasticGrade,
    Exam,
    ExamSubject,
    GradeBand,
    GradeScale,
    MarkEntry,
    ParentLink,
    ReleaseSchedule,
    Section,
    Student,
    Subject,
    User,
)


def results_home(request):
    role = request.user.role
    if role == User.Role.TEACHER:
        return redirect("marks_teacher")
    if role == User.Role.PARENT:
        return redirect("marks_parent")
    if role == User.Role.COORDINATOR:
        return redirect("marks_review")
    if role == User.Role.MANAGEMENT:
        return redirect("marks_office")
    return redirect("marks_admin")


results_home = role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.TEACHER,
    User.Role.PARENT,
    User.Role.MANAGEMENT,
)(results_home)


def marks_teacher(request):
    rows = teacher_mark_assignments(request.user)
    exams = Exam.objects.filter(school=request.user.school, archived_at__isnull=True)
    return render(
        request,
        "school/marks_teacher.html",
        {"assignments": rows, "exams": exams},
    )


marks_teacher = role_required(User.Role.TEACHER, User.Role.ADMIN, User.Role.COORDINATOR)(marks_teacher)


def marks_grid(request, exam_id, section_id, subject_id):
    user = request.user
    school = user.school
    exam = get_object_or_404(Exam, pk=exam_id, school=school, archived_at__isnull=True)
    section = get_object_or_404(Section, pk=section_id, school=school, archived_at__isnull=True)
    subject = get_object_or_404(Subject, pk=subject_id, school=school)
    if not can_enter_marks(user, section, subject) and user.role not in (
        User.Role.ADMIN,
        User.Role.COORDINATOR,
    ):
        raise PermissionDenied
    if user.role == User.Role.TEACHER and not can_enter_marks(user, section, subject):
        raise PermissionDenied

    item = open_marks_sheet(exam, subject, section)
    students = list(
        Student.objects.filter(
            school=school, section=section, archived_at__isnull=True
        ).order_by("roll_number", "pk")
    )
    try:
        max_marks = max_marks_for(exam, subject)
    except WorkflowError as exc:
        messages.error(request, str(exc))
        return redirect("results")

    unsaved = {}
    if request.method == "POST":
        action = request.POST.get("action")
        saved = False
        try:
            if action in ("save", "submit"):
                if item is None:
                    item = ensure_marks_draft(user, exam, subject, section)
                rows = _posted_mark_rows(request, students)
                item = save_mark_entries(item, user, rows)
                saved = True
                if action == "submit":
                    item = submit(item, user)
                    messages.success(request, "Marks submitted for review.")
                    return redirect("marks_sheet", pk=item.pk)
                left = len(students_without_marks(item))
                note = f" {left} student{'' if left == 1 else 's'} still to fill in." if left else ""
                messages.success(request, f"Draft saved.{note}")
                return redirect(
                    "marks_grid",
                    exam_id=exam.pk,
                    section_id=section.pk,
                    subject_id=subject.pk,
                )
            if action == "open":
                item = ensure_marks_draft(
                    user, exam, subject, section, reason=request.POST.get("reason") or "Update marks"
                )
                messages.success(request, "Draft opened.")
                return redirect(
                    "marks_grid",
                    exam_id=exam.pk,
                    section_id=section.pk,
                    subject_id=subject.pk,
                )
        except PermissionDenied:
            raise
        except WorkflowError as exc:
            note = " Your marks are saved as a draft." if saved else ""
            messages.error(request, f"{exc}{note}")
            if action in ("save", "submit") and not saved:
                # Show the page again with what was typed, so nothing is lost.
                unsaved = {row["student"].pk: row for row in _posted_mark_rows(request, students)}
        if not unsaved:
            return redirect(
                "marks_grid",
                exam_id=exam.pk,
                section_id=section.pk,
                subject_id=subject.pk,
            )

    entries = {}
    if item is not None:
        entries = {e.student_id: e for e in item.mark_entries.all()}
    can_edit = (
        item is not None
        and item.state in ("draft", "returned")
        and item.superseded_at is None
        and can_enter_marks(user, section, subject)
    ) or (item is None and can_enter_marks(user, section, subject))
    grid = []
    for student in students:
        entry = entries.get(student.pk)
        typed = unsaved.get(student.pk)
        if typed:
            status, marks = typed["status"], typed["marks"]
        elif entry:
            status, marks = entry.status, entry.marks
        else:
            status, marks = MarkEntry.Status.SCORED, None
        grid.append(
            {"student": student, "status": status, "marks": "" if marks is None else marks}
        )
    return render(
        request,
        "school/marks_grid.html",
        {
            "exam": exam,
            "section": section,
            "subject": subject,
            "item": item,
            "grid": grid,
            "max_marks": max_marks,
            "can_edit": can_edit,
            "statuses": MarkEntry.Status.choices,
        },
    )


marks_grid = role_required(
    User.Role.ADMIN, User.Role.COORDINATOR, User.Role.TEACHER
)(marks_grid)


def marks_sheet(request, pk):
    """Review / approve / return / correct a marks work item."""
    user = request.user
    item = get_object_or_404(
        WorkItem.objects.select_related(
            "marks_sheet__exam",
            "marks_sheet__subject",
            "marks_sheet__section",
            "submitted_by",
            "created_by",
        ).prefetch_related("mark_entries__student", "events__actor"),
        pk=pk,
        school=user.school,
        kind=WorkItem.Kind.MARKS,
    )
    sheet = getattr(item, "marks_sheet", None)
    return_form = ReturnForm()
    correction_form = CorrectionForm()
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "approve":
                item = approve(item, user)
                messages.success(request, "Marks approved.")
            elif action == "return":
                return_form = ReturnForm(request.POST)
                if return_form.is_valid():
                    item = return_to_author(item, user, return_form.cleaned_data["note"])
                    messages.success(request, "Returned to the teacher.")
                else:
                    messages.error(request, "Say why you are returning this.")
            elif action == "publish":
                item = publish(item, user)
                messages.success(request, "Marks published.")
            elif action == "correct":
                correction_form = CorrectionForm(request.POST)
                if correction_form.is_valid():
                    correction = request_correction(item, user, correction_form.cleaned_data["reason"])
                    messages.success(request, "Correction draft opened.")
                    return redirect("marks_sheet", pk=correction.pk)
                messages.error(request, "A correction needs a reason.")
        except PermissionDenied:
            raise
        except WorkflowError as exc:
            messages.error(request, str(exc))
        return redirect("marks_sheet", pk=item.pk)

    from workflow.services import actions_for

    actions = actions_for(user, item)
    rows = list(item.mark_entries.select_related("student").order_by("student__roll_number"))
    return render(
        request,
        "school/marks_sheet.html",
        {
            "item": item,
            "sheet": sheet,
            "rows": rows,
            "actions": actions,
            "return_form": return_form,
            "correction_form": correction_form,
            "approvers": eligible_approvers(item),
        },
    )


marks_sheet = role_required(
    User.Role.ADMIN, User.Role.COORDINATOR, User.Role.TEACHER
)(marks_sheet)


def marks_review(request):
    school = request.user.school
    pending = pending_marks_reviews(school)
    exams = Exam.objects.filter(school=school, archived_at__isnull=True)
    exam_id = request.GET.get("exam")
    section_id = request.GET.get("section")
    summary = None
    exam = None
    section = None
    if exam_id and section_id:
        exam = get_object_or_404(Exam, pk=exam_id, school=school)
        section = get_object_or_404(Section, pk=section_id, school=school)
        summary = class_marks_summary(exam, section)
    sections = Section.objects.filter(school=school, archived_at__isnull=True)
    return render(
        request,
        "school/marks_review.html",
        {
            "pending": pending,
            "exams": exams,
            "sections": sections,
            "exam": exam,
            "section": section,
            "summary": summary,
        },
    )


marks_review = role_required(User.Role.ADMIN, User.Role.COORDINATOR)(marks_review)


def marks_admin(request):
    if not can_manage_marks_setup(request.user):
        raise PermissionDenied
    school = request.user.school
    ensure_default_grade_scale(school)
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "add_exam":
                Exam.objects.create(
                    school=school,
                    academic_year=(request.POST.get("academic_year") or "").strip(),
                    name=(request.POST.get("name") or "").strip(),
                    term=(request.POST.get("term") or "").strip(),
                    weight=Decimal(request.POST.get("weight") or "1"),
                )
                messages.success(request, "Exam added.")
            elif action == "add_exam_subject":
                exam = get_object_or_404(Exam, pk=int(request.POST.get("exam")), school=school)
                subject = get_object_or_404(Subject, pk=int(request.POST.get("subject")), school=school)
                ExamSubject.objects.create(
                    school=school,
                    exam=exam,
                    subject=subject,
                    max_marks=Decimal(request.POST.get("max_marks") or "0"),
                )
                messages.success(request, "Subject added to exam.")
            elif action == "save_pass_mark":
                scale = active_grade_scale(school)
                scale.pass_mark = Decimal(request.POST.get("pass_mark") or "33")
                scale.save(update_fields=["pass_mark"])
                messages.success(request, "Pass mark updated.")
            elif action == "add_band":
                scale = active_grade_scale(school)
                GradeBand.objects.create(
                    school=school,
                    scale=scale,
                    code=(request.POST.get("code") or "").strip().upper(),
                    label=(request.POST.get("label") or "").strip(),
                    min_percent=Decimal(request.POST.get("min_percent") or "0"),
                    max_percent=Decimal(request.POST.get("max_percent") or "0"),
                    sort_order=int(request.POST.get("sort_order") or "0"),
                )
                messages.success(request, "Grade band added.")
            elif action == "release":
                year = (request.POST.get("academic_year") or "").strip()
                term = (request.POST.get("term") or "").strip()
                if request.POST.get("release_now") == "1":
                    set_release_schedule(request.user, year, term, release_now=True)
                    messages.success(request, "Report cards released to parents.")
                else:
                    raw = request.POST.get("release_at") or ""
                    when = timezone.make_aware(
                        datetime.strptime(raw, "%Y-%m-%dT%H:%M"),
                        timezone.get_current_timezone(),
                    )
                    set_release_schedule(request.user, year, term, release_at=when)
                    messages.success(request, "Release scheduled.")
            elif action == "open_report_cards":
                year = (request.POST.get("academic_year") or "").strip()
                term = (request.POST.get("term") or "").strip()
                section = get_object_or_404(
                    Section, pk=int(request.POST.get("section")), school=school
                )
                count = 0
                for student in Student.objects.filter(
                    school=school, section=section, archived_at__isnull=True
                ):
                    card = ensure_report_card_draft(request.user, student, year, term)
                    count += 1
                messages.success(request, f"Opened {count} report card draft(s).")
        except (ValueError, TypeError, InvalidOperation, PermissionDenied) as exc:
            if isinstance(exc, PermissionDenied):
                raise
            messages.error(request, "Check the form values and try again.")
        except WorkflowError as exc:
            messages.error(request, str(exc))
        except Exception:
            messages.error(request, "Could not save that. Is the name already used?")
        return redirect("marks_admin")

    return render(
        request,
        "school/marks_admin.html",
        {
            "exams": Exam.objects.filter(school=school, archived_at__isnull=True).prefetch_related(
                "exam_subjects__subject"
            ),
            "subjects": Subject.objects.filter(school=school, archived_at__isnull=True),
            "scale": active_grade_scale(school),
            "bands": GradeBand.objects.filter(school=school, scale=active_grade_scale(school)),
            "schedules": ReleaseSchedule.objects.filter(school=school),
            "sections": Section.objects.filter(school=school, archived_at__isnull=True),
            "can_release": can_release_report_cards(request.user),
        },
    )


marks_admin = role_required(User.Role.ADMIN, User.Role.COORDINATOR)(marks_admin)


def marks_parent(request):
    cards = visible_report_cards_for_parent(request.user)
    return render(request, "school/marks_parent.html", {"cards": cards})


marks_parent = role_required(User.Role.PARENT)(marks_parent)


def marks_report_card(request, pk):
    """Parent (or office) view of a published report card."""
    user = request.user
    item = get_object_or_404(
        WorkItem.objects.select_related("report_card__student__section"),
        pk=pk,
        school=user.school,
        kind=WorkItem.Kind.REPORT_CARD,
    )
    card = item.report_card
    if user.role == User.Role.PARENT:
        if item.state != WorkItem.State.PUBLISHED or item.superseded_at is not None:
            raise Http404
        if not ParentLink.objects.filter(
            school=user.school, parent=user, student=card.student
        ).exists():
            raise Http404
        if not parents_may_see_report_cards(user.school, card.academic_year, card.term):
            raise Http404
    elif user.role not in (
        User.Role.ADMIN,
        User.Role.COORDINATOR,
        User.Role.MANAGEMENT,
        User.Role.TEACHER,
    ):
        raise PermissionDenied
    return render(
        request,
        "school/marks_report_card.html",
        {"item": item, "card": card, "snapshot": card.snapshot or {}, "print": request.GET.get("print") == "1"},
    )


marks_report_card = role_required(
    User.Role.ADMIN,
    User.Role.COORDINATOR,
    User.Role.TEACHER,
    User.Role.PARENT,
    User.Role.MANAGEMENT,
)(marks_report_card)


def marks_office(request):
    school = request.user.school
    exams = Exam.objects.filter(school=school, archived_at__isnull=True)
    sections = Section.objects.filter(school=school, archived_at__isnull=True)
    exam = section = result = None
    exam_id = request.GET.get("exam")
    section_id = request.GET.get("section")
    if exam_id and section_id:
        exam = get_object_or_404(Exam, pk=exam_id, school=school)
        section = get_object_or_404(Section, pk=section_id, school=school)
        result = class_result_rows(exam, section)
    return render(
        request,
        "school/marks_office.html",
        {
            "exams": exams,
            "sections": sections,
            "exam": exam,
            "section": section,
            "result": result,
        },
    )


marks_office = role_required(
    User.Role.ADMIN, User.Role.COORDINATOR, User.Role.MANAGEMENT
)(marks_office)


def marks_office_csv(request, exam_id, section_id):
    school = request.user.school
    exam = get_object_or_404(Exam, pk=exam_id, school=school)
    section = get_object_or_404(Section, pk=section_id, school=school)
    result = class_result_rows(exam, section)
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="results-{section.grade}{section.name}-{exam.name}.csv"'
    )
    writer = csv.writer(response)
    header = ["Roll", "Name", "Admission"] + [es.subject.code for es in result["subjects"]]
    writer.writerow(header)
    for row in result["rows"]:
        writer.writerow(
            [
                row["student"].roll_number,
                row["student"].full_name,
                row["student"].admission_number,
            ]
            + [cell["display"] for cell in row["cells"]]
        )
    return response


marks_office_csv = role_required(
    User.Role.ADMIN, User.Role.COORDINATOR, User.Role.MANAGEMENT
)(marks_office_csv)


def marks_co_scholastic(request, section_id):
    user = request.user
    section = get_object_or_404(Section, pk=section_id, school=user.school)
    if not can_enter_co_scholastic(user, section):
        raise PermissionDenied
    year = (request.GET.get("year") or request.POST.get("academic_year") or "").strip()
    term = (request.GET.get("term") or request.POST.get("term") or "").strip()
    students = list(
        Student.objects.filter(
            school=user.school, section=section, archived_at__isnull=True
        ).order_by("roll_number")
    )
    if request.method == "POST":
        year = (request.POST.get("academic_year") or "").strip()
        term = (request.POST.get("term") or "").strip()
        try:
            for student in students:
                for area, _label in CoScholasticGrade.Area.choices:
                    key = f"grade_{student.pk}_{area}"
                    grade = (request.POST.get(key) or "").strip()
                    if grade:
                        save_co_scholastic(user, student, year, term, area, grade)
            messages.success(request, "Co-scholastic grades saved.")
        except WorkflowError as exc:
            messages.error(request, str(exc))
        return redirect(f"{request.path}?year={year}&term={term}")

    existing = {}
    if year and term:
        for g in CoScholasticGrade.objects.filter(
            school=user.school,
            student__section=section,
            academic_year=year,
            term=term,
        ):
            existing[f"{g.student_id}_{g.area}"] = g.grade
    grid = []
    for student in students:
        cells = []
        for area, label in CoScholasticGrade.Area.choices:
            cells.append(
                {
                    "area": area,
                    "label": label,
                    "grade": existing.get(f"{student.pk}_{area}", ""),
                }
            )
        grid.append({"student": student, "cells": cells})
    return render(
        request,
        "school/marks_co_scholastic.html",
        {
            "section": section,
            "grid": grid,
            "areas": CoScholasticGrade.Area.choices,
            "year": year,
            "term": term,
        },
    )


marks_co_scholastic = role_required(User.Role.ADMIN, User.Role.TEACHER)(marks_co_scholastic)


def report_card_review(request, pk):
    user = request.user
    item = get_object_or_404(
        WorkItem.objects.select_related("report_card__student__section"),
        pk=pk,
        school=user.school,
        kind=WorkItem.Kind.REPORT_CARD,
    )
    return_form = ReturnForm()
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "submit":
                item = submit(item, user)
                messages.success(request, "Report card submitted.")
            elif action == "approve":
                item = approve(item, user)
                messages.success(request, "Report card approved.")
            elif action == "return":
                return_form = ReturnForm(request.POST)
                if return_form.is_valid():
                    item = return_to_author(item, user, return_form.cleaned_data["note"])
                    messages.success(request, "Returned.")
            elif action == "publish":
                if not can_release_report_cards(user):
                    raise PermissionDenied
                item = publish(item, user)
                card = item.report_card
                schedule, _ = ReleaseSchedule.objects.get_or_create(
                    school=user.school,
                    academic_year=card.academic_year,
                    term=card.term,
                )
                now = timezone.now()
                if schedule.released_at is None:
                    schedule.released_at = now
                    schedule.release_at = schedule.release_at or now
                    schedule.released_by = user
                    schedule.save()
                messages.success(request, "Report card released.")
        except PermissionDenied:
            raise
        except WorkflowError as exc:
            messages.error(request, str(exc))
        return redirect("report_card_review", pk=item.pk)
    from workflow.services import actions_for

    return render(
        request,
        "school/marks_report_card.html",
        {
            "item": item,
            "card": item.report_card,
            "snapshot": item.report_card.snapshot or {},
            "actions": actions_for(user, item),
            "return_form": return_form,
            "review_mode": True,
        },
    )


report_card_review = role_required(User.Role.ADMIN, User.Role.COORDINATOR)(report_card_review)


def _posted_mark_rows(request, students):
    rows = []
    for student in students:
        status = (request.POST.get(f"status_{student.pk}") or MarkEntry.Status.SCORED).strip()
        raw = request.POST.get(f"marks_{student.pk}")
        marks = None
        if status == MarkEntry.Status.SCORED and raw not in (None, ""):
            marks = raw.strip() or None
        rows.append({"student": student, "status": status, "marks": marks})
    return rows
