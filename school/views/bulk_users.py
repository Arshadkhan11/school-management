"""Bulk CSV import and credentials download for school admins."""

from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from ..access import role_required
from ..models import BulkImportBatch, CredentialsSheet, User
from ..people_services import (
    PeopleError,
    commit_bulk_import,
    csv_template,
    download_credentials_sheet,
    dry_run_bulk_import,
)


@role_required(User.Role.ADMIN)
def bulk_import_home(request):
    kinds = [
        {
            "kind": BulkImportBatch.Kind.TEACHERS,
            "label": "Teachers",
            "help": "Logins, employee codes, subjects, and class-teacher sections.",
        },
        {
            "kind": BulkImportBatch.Kind.PARENTS,
            "label": "Parents",
            "help": "Parent logins linked to admission numbers.",
        },
        {
            "kind": BulkImportBatch.Kind.STUDENTS,
            "label": "Students",
            "help": "Roll entries (no login). Grade and section must already exist.",
        },
        {
            "kind": BulkImportBatch.Kind.LINKS,
            "label": "Parent–student links",
            "help": "Connect an existing parent username to an admission number.",
        },
    ]
    return render(
        request,
        "school/bulk_import.html",
        {
            "title": "Bulk import",
            "lede": "Download a template, upload a CSV for a dry run, then confirm. Nothing is created until you confirm.",
            "kinds": kinds,
            "modes": BulkImportBatch.Mode.choices,
        },
    )


@role_required(User.Role.ADMIN)
def bulk_template(request, kind):
    if kind not in BulkImportBatch.Kind.values:
        messages.error(request, "Unknown template.")
        return redirect("bulk_import")
    body = csv_template(kind)
    response = HttpResponse(body, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{kind}-template.csv"'
    return response


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def bulk_upload(request, kind):
    if kind not in BulkImportBatch.Kind.values:
        messages.error(request, "Unknown import type.")
        return redirect("bulk_import")
    school = request.user.school
    if request.method == "POST":
        upload = request.FILES.get("file")
        mode = request.POST.get("mode") or BulkImportBatch.Mode.SKIP
        if upload is None:
            messages.error(request, "Choose a CSV file to upload.")
            return redirect("bulk_upload", kind=kind)
        try:
            batch = dry_run_bulk_import(
                actor=request.user,
                school=school,
                kind=kind,
                content=upload.read(),
                mode=mode,
            )
        except PeopleError as exc:
            messages.error(request, exc.messages[0] if getattr(exc, "messages", None) else str(exc))
            return redirect("bulk_upload", kind=kind)
        return redirect("bulk_preview", pk=batch.pk)
    return render(
        request,
        "school/bulk_upload.html",
        {
            "title": f"Upload {kind} CSV",
            "lede": "We run a dry run first and show every row. Confirm only when the preview is clean.",
            "kind": kind,
            "template_url": reverse("bulk_template", args=[kind]),
            "modes": BulkImportBatch.Mode.choices,
        },
    )


@role_required(User.Role.ADMIN)
def bulk_preview(request, pk):
    school = request.user.school
    batch = get_object_or_404(
        BulkImportBatch, pk=pk, school=school, created_by=request.user
    )
    return render(
        request,
        "school/bulk_preview.html",
        {
            "title": "Import preview",
            "lede": (
                "Fix the errors and upload again."
                if batch.error_count
                else "Looks clean. Confirm to create these rows in one go."
            ),
            "batch": batch,
            "rows": batch.preview,
        },
    )


@role_required(User.Role.ADMIN)
@require_POST
def bulk_confirm(request, pk):
    school = request.user.school
    batch = get_object_or_404(
        BulkImportBatch, pk=pk, school=school, created_by=request.user
    )
    try:
        result = commit_bulk_import(actor=request.user, school=school, batch=batch)
    except PeopleError as exc:
        messages.error(request, exc.messages[0] if getattr(exc, "messages", None) else str(exc))
        return redirect("bulk_preview", pk=batch.pk)
    sheet = result["sheet"]
    if sheet:
        messages.success(
            request,
            f"Import finished. Download the credentials sheet once — it expires and cannot be opened twice.",
        )
        return redirect("bulk_credentials", token=sheet.token)
    messages.success(request, "Import finished. No new logins needed a password sheet.")
    return redirect("bulk_import")


@role_required(User.Role.ADMIN)
def bulk_credentials(request, token):
    school = request.user.school
    sheet = CredentialsSheet.objects.filter(school=school, token=token).first()
    if sheet is None:
        messages.error(request, "That credentials sheet was not found.")
        return redirect("bulk_import")
    return render(
        request,
        "school/bulk_credentials.html",
        {
            "title": "Credentials sheet",
            "lede": "Download once. Temporary passwords are not stored after download and are never emailed.",
            "sheet": sheet,
            "available": sheet.is_available,
        },
    )


@role_required(User.Role.ADMIN)
@require_POST
def bulk_credentials_download(request, token):
    school = request.user.school
    try:
        body = download_credentials_sheet(actor=request.user, school=school, token=token)
    except PeopleError as exc:
        messages.error(request, exc.messages[0] if getattr(exc, "messages", None) else str(exc))
        return redirect("bulk_import")
    response = HttpResponse(body, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="credentials-once.csv"'
    return response
