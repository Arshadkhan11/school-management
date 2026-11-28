"""Sandbox screens. They call the workflow service and never set state themselves."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.safestring import mark_safe

from school.access import can_create_sandbox_item, can_open_workflow_sandbox

from . import rules
from .forms import CorrectionForm, CreateWorkItemForm, EditWorkItemForm, PublishForm, ReturnForm
from .models import WorkItem
from .services import (
    WorkflowError,
    actions_for,
    approve,
    create_item,
    edit,
    publish,
    request_correction,
    return_to_author,
    submit,
)


def sandbox_required(view):
    """Admin (DEBUG) or platform only. Teachers and coordinators cannot open the sandbox."""

    @login_required
    def wrapper(request, *args, **kwargs):
        if not can_open_workflow_sandbox(request.user):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapper


def _chip_html(item):
    # nosec B308 B703 — chip.html + item.chip are server-controlled status labels, not user HTML
    return mark_safe(render_to_string("components/chip.html", item.chip))


def _rows(items):
    rows = []
    for item in items:
        section = item.section.label if item.section_id else "—"
        rows.append(
            {
                "pairs": [
                    {"label": "Title", "value": item.title},
                    {"label": "Kind", "value": item.get_kind_display()},
                    {"label": "Section", "value": section},
                    {"label": "Revision", "value": str(item.revision)},
                    {"label": "State", "value": _chip_html(item)},
                ],
                "url": item.get_absolute_url(),
                "action": "Open",
            }
        )
    return rows


@sandbox_required
def sandbox(request):
    creating = can_create_sandbox_item(request.user)
    form = None
    if request.method == "POST":
        if not creating:
            raise PermissionDenied
        form = CreateWorkItemForm(request.POST, school=request.user.school)
        if form.is_valid():
            try:
                item = create_item(
                    actor=request.user,
                    owner=form.cleaned_data["owner"],
                    school=request.user.school,
                    kind=form.cleaned_data["kind"],
                    title=form.cleaned_data["title"],
                    section=form.cleaned_data["section"],
                    due_at=form.cleaned_data["due_at"],
                )
            except WorkflowError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, "Test item created.")
                return redirect(item)
    elif creating:
        form = CreateWorkItemForm(school=request.user.school)
    items = (
        WorkItem.objects.filter(school=request.user.school)
        .select_related("section")
        .order_by("-pk")
    )
    return render(
        request,
        "workflow/sandbox.html",
        {
            "form": form,
            "rows": _rows(items),
            "headers": ["Title", "Kind", "Section", "Revision", "State"],
            "has_items": items.exists(),
        },
    )


@sandbox_required
def item_detail(request, pk):
    item = get_object_or_404(
        WorkItem.objects.select_related(
            "section",
            "created_by",
            "submitted_by",
            "approved_by",
            "published_by",
            "supersedes",
        ),
        pk=pk,
        school=request.user.school,
    )
    edit_form = EditWorkItemForm(initial={"title": item.title})
    return_form = ReturnForm()
    publish_form = PublishForm()
    correction_form = CorrectionForm()
    if request.method == "POST":
        action = request.POST.get("action", "")
        try:
            moved = _post(request, item, action)
        except WorkflowError as exc:
            messages.error(request, str(exc))
            return redirect(item)
        if moved is not None:
            return moved
        if action == "edit":
            edit_form = EditWorkItemForm(request.POST)
        elif action == "return":
            return_form = ReturnForm(request.POST)
        elif action == "publish":
            publish_form = PublishForm(request.POST)
        elif action == "correct":
            correction_form = CorrectionForm(request.POST)
    keys = actions_for(request.user, item)
    primary = next(
        (key for key in ("submit", "approve", "publish", "correct", "edit", "return") if key in keys),
        "",
    )
    events = item.events.select_related("actor")
    return render(
        request,
        "workflow/detail.html",
        {
            "item": item,
            "events": events,
            "keys": keys,
            "primary": primary,
            "edit_form": edit_form,
            "return_form": return_form,
            "publish_form": publish_form,
            "correction_form": correction_form,
            "sandbox_url": reverse("workflow_sandbox"),
            "live_on_submit": item.kind in rules.LIVE_ON_SUBMIT,
            "approve_publishes": item.kind in rules.APPROVE_ALSO_PUBLISHES,
        },
    )


def _post(request, item, action):
    """Run one service call. Return a redirect, or None when the form needs to be shown again."""
    user = request.user
    if action == "submit":
        item = submit(item, user)
        messages.success(request, _submit_message(item))
        return redirect(item)
    if action == "approve":
        item = approve(item, user)
        if item.state == WorkItem.State.PUBLISHED:
            messages.success(request, "Approved and published.")
        else:
            messages.success(request, "Approved. It is not published yet.")
        return redirect(item)
    if action == "edit":
        form = EditWorkItemForm(request.POST)
        if not form.is_valid():
            return None
        edit(item, user, {"title": form.cleaned_data["title"]})
        messages.success(request, "Changes saved.")
        return redirect(item)
    if action == "return":
        form = ReturnForm(request.POST)
        if not form.is_valid():
            return None
        return_to_author(item, user, form.cleaned_data["note"])
        messages.success(request, "Returned to the author.")
        return redirect(item)
    if action == "publish":
        form = PublishForm(request.POST)
        if not form.is_valid():
            return None
        item = publish(item, user, publish_at=form.cleaned_data["publish_at"])
        if item.state == WorkItem.State.PUBLISHED:
            messages.success(request, "Published.")
        else:
            when = timezone.localtime(item.publish_at).strftime("%d %b %Y, %H:%M")
            messages.success(request, f"Release time saved for {when}. It stays approved until then.")
        return redirect(item)
    if action == "correct":
        form = CorrectionForm(request.POST)
        if not form.is_valid():
            return None
        correction = request_correction(item, user, form.cleaned_data["reason"])
        messages.success(
            request,
            "Correction started. The original stays live until this one is published.",
        )
        return redirect(correction)
    raise WorkflowError("That action is not available.")


def _submit_message(item):
    if item.kind != WorkItem.Kind.ATTENDANCE or item.edit_until is None:
        return "Submitted for review."
    until = timezone.localtime(item.edit_until).strftime("%H:%M")
    if timezone.now() < item.edit_until:
        return f"Submitted. This register is live. It can be edited until {until}."
    return "Submitted. This register is live. The edit cutoff has passed, so a later change needs a correction."
