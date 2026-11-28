"""Parent consent gate, consent history, office consent board, public privacy page."""

from __future__ import annotations

import csv

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods

from school.access import role_required
from school.i18n.privacy import strings
from school.models import (
    REQUIRED_CONSENT_PURPOSES,
    ConsentPurpose,
    ConsentRecord,
    PrivacyNotice,
    Section,
    User,
)
from school.calendar import record_school_audit
from school.people_services import neutralize_csv_cell
from school.privacy import (
    PrivacyError,
    consent_status_for_section,
    current_published_notice,
    latest_decision,
    parent_children,
    parent_needs_consent,
    record_consent_batch,
)
from school.models import SchoolAuditEvent


def privacy_notice_public(request):
    """Published notice for the school on this host (readable without login)."""
    school = getattr(request, "school", None)
    notice = current_published_notice(school) if school else None
    copy = strings("en")
    return render(
        request,
        "school/privacy_notice.html",
        {"notice": notice, "copy": copy, "is_draft_fallback": notice is None},
    )


@login_required
@require_http_methods(["GET", "POST"])
def consent_gate(request):
    """Parent must accept the current notice before child data pages."""
    user = request.user
    if user.role != User.Role.PARENT:
        return redirect("home")
    school = request.user.school
    notice = current_published_notice(school)
    copy = strings("en")
    if notice is None:
        messages.info(request, "No published privacy notice yet. Contact the school office.")
        return redirect("home")
    children = parent_children(user)
    error = ""
    if request.method == "POST":
        decisions = {
            ConsentPurpose.CORE_SCHOOL_SERVICE: True,  # required tick
            ConsentPurpose.WHATSAPP_UPDATES: request.POST.get("whatsapp") == "on",
            ConsentPurpose.AI_FEATURES: request.POST.get("ai") == "on",
        }
        if request.POST.get("core") != "on":
            error = copy["purpose_core_help"]
        elif request.POST.get("confirm") != "on":
            error = "Tick the box to confirm you have read the notice."
        else:
            try:
                ip = getattr(request, "client_ip", None) or request.META.get("REMOTE_ADDR", "")
                record_consent_batch(
                    school=school,
                    parent=user,
                    notice=notice,
                    decisions=decisions,
                    source_ip=ip,
                )
                messages.success(request, "Thank you. Your choices were saved.")
                return redirect("home")
            except PrivacyError as exc:
                error = exc.message
    return render(
        request,
        "school/consent_gate.html",
        {
            "notice": notice,
            "copy": copy,
            "children": children,
            "error": error,
            "purposes": ConsentPurpose,
        },
    )


@role_required(User.Role.PARENT)
@require_http_methods(["GET", "POST"])
def consent_history(request):
    copy = strings("en")
    rows = ConsentRecord.objects.filter(school=request.user.school, parent=request.user).select_related(
        "student", "notice"
    )[:200]
    children = parent_children(request.user)
    notice = current_published_notice(request.user.school)
    error = ""
    if request.method == "POST":
        purpose = (request.POST.get("purpose") or "").strip()
        student_id = request.POST.get("student")
        if purpose in REQUIRED_CONSENT_PURPOSES:
            error = copy["withdraw_required_help"]
        elif purpose not in ConsentPurpose.values:
            error = "Unknown purpose."
        elif notice is None:
            error = "No published notice."
        else:
            try:
                ip = getattr(request, "client_ip", None) or request.META.get("REMOTE_ADDR", "")
                record_consent_batch(
                    school=request.user.school,
                    parent=request.user,
                    notice=notice,
                    decisions={purpose: False},
                    source_ip=ip,
                    student_ids=[int(student_id)] if student_id else None,
                )
                messages.success(request, "Optional consent turned off.")
                return redirect("consent_history")
            except (PrivacyError, ValueError) as exc:
                error = getattr(exc, "message", str(exc))
    current = []
    if notice:
        for child in children:
            for purpose in ConsentPurpose.values:
                row = latest_decision(request.user.school, request.user, child, purpose, notice=notice)
                current.append({"child": child, "purpose": purpose, "row": row})
    return render(
        request,
        "school/consent_history.html",
        {
            "copy": copy,
            "rows": rows,
            "current": current,
            "error": error,
            "required": REQUIRED_CONSENT_PURPOSES,
        },
    )


@role_required(User.Role.ADMIN, User.Role.COORDINATOR)
def consent_office(request):
    school = request.user.school
    sections = Section.objects.filter(school=school, archived_at__isnull=True).order_by("grade_sort", "name")
    section_id = request.GET.get("section")
    section = None
    status = None
    if section_id:
        section = get_object_or_404(Section, pk=section_id, school=school)
        status = consent_status_for_section(school, section)
    return render(
        request,
        "school/consent_office.html",
        {"sections": sections, "section": section, "status": status},
    )


@role_required(User.Role.ADMIN, User.Role.COORDINATOR)
@require_GET
def consent_office_csv(request):
    school = request.user.school
    section = get_object_or_404(Section, pk=request.GET.get("section"), school=school)
    status = consent_status_for_section(school, section)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="consent-{section.pk}.csv"'
    writer = csv.writer(response)
    writer.writerow(["student", "admission", "parent", "parent_username", "reason"])
    for row in status["missing"]:
        student = row["student"]
        parent = row["parent"]
        writer.writerow(
            [
                neutralize_csv_cell(student.full_name),
                neutralize_csv_cell(student.admission_number),
                neutralize_csv_cell(parent.full_name if parent else ""),
                neutralize_csv_cell(parent.username if parent else ""),
                neutralize_csv_cell(row["reason"]),
            ]
        )
    record_school_audit(
        school,
        request.user,
        SchoolAuditEvent.Action.CONSENT_EXPORT,
        note=f"Consent CSV for {section.label}",
        new_value={"section_id": section.pk, "missing": len(status["missing"])},
    )
    return response
