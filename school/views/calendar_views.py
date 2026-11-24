"""School calendar admin: weekly offs, holidays, events, special working days."""

from datetime import date

from django.contrib import messages
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from ..access import role_required
from ..calendar import (
    WEEKDAY_LABELS,
    bulk_add_calendar_entries,
    create_calendar_entry,
    delete_calendar_entry,
    school_settings,
    update_calendar_entry,
    update_weekly_offs,
)
from ..forms import BulkCalendarForm, CalendarEntryForm, WeeklyOffsForm
from ..models import CalendarEntry, User


@role_required(User.Role.ADMIN)
def calendar_home(request):
    school = request.user.school
    settings = school_settings(school)
    entries = CalendarEntry.objects.filter(school=school).order_by("start_date", "pk")
    weekly_form = WeeklyOffsForm(initial={"weekly_offs": settings.weekly_off_weekdays()})
    entry_form = CalendarEntryForm()
    bulk_form = BulkCalendarForm()

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "weekly_offs":
            weekly_form = WeeklyOffsForm(request.POST)
            if weekly_form.is_valid():
                update_weekly_offs(school, request.user, weekly_form.cleaned_data["weekly_offs"])
                messages.success(request, "Weekly days off saved.")
                return redirect("school_calendar")
        elif action == "add_entry":
            entry_form = CalendarEntryForm(request.POST)
            if entry_form.is_valid():
                create_calendar_entry(
                    school,
                    request.user,
                    name=entry_form.cleaned_data["name"],
                    entry_type=entry_form.cleaned_data["entry_type"],
                    start_date=entry_form.cleaned_data["start_date"],
                    end_date=entry_form.cleaned_data["end_date"],
                )
                messages.success(request, "Calendar entry added.")
                return redirect("school_calendar")
        elif action == "bulk_add":
            bulk_form = BulkCalendarForm(request.POST)
            if bulk_form.is_valid():
                created, errors = bulk_add_calendar_entries(
                    school, request.user, bulk_form.cleaned_data["dates"]
                )
                if errors:
                    for err in errors:
                        bulk_form.add_error("dates", err)
                else:
                    messages.success(request, f"Added {len(created)} calendar entr{'y' if len(created)==1 else 'ies'}.")
                    return redirect("school_calendar")
        elif action == "delete_entry":
            entry = get_object_or_404(CalendarEntry, pk=request.POST.get("entry"), school=school)
            delete_calendar_entry(entry, request.user)
            messages.success(request, "Calendar entry removed.")
            return redirect("school_calendar")

    return render(
        request,
        "school/calendar.html",
        {
            "entries": entries,
            "weekly_form": weekly_form,
            "entry_form": entry_form,
            "bulk_form": bulk_form,
            "weekday_labels": WEEKDAY_LABELS,
            "weekly_offs": settings.weekly_off_weekdays(),
        },
    )


@role_required(User.Role.ADMIN)
def calendar_edit(request, pk):
    school = request.user.school
    entry = get_object_or_404(CalendarEntry, pk=pk, school=school)
    if request.method == "POST":
        form = CalendarEntryForm(request.POST)
        if form.is_valid():
            update_calendar_entry(
                entry,
                request.user,
                name=form.cleaned_data["name"],
                entry_type=form.cleaned_data["entry_type"],
                start_date=form.cleaned_data["start_date"],
                end_date=form.cleaned_data["end_date"],
            )
            messages.success(request, "Calendar entry saved.")
            return redirect("school_calendar")
    else:
        form = CalendarEntryForm(
            initial={
                "name": entry.name,
                "entry_type": entry.entry_type,
                "start_date": entry.start_date,
                "end_date": entry.end_date,
            }
        )
    return render(
        request,
        "school/calendar_edit.html",
        {"form": form, "entry": entry},
    )
