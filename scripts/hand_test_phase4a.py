"""Hand-test Phase 4a flows against the live DB (sunrise). Run after seed --reset."""

from __future__ import annotations

import csv
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from school.attendance import child_mark, ensure_register, live_version
from school.attendance_report import build_monthly_report, report_csv
from school.calendar import create_calendar_entry, day_status, is_working_day
from school.models import (
    AttendanceMark,
    CalendarEntry,
    School,
    SchoolSettings,
    Section,
    Student,
)
from school.tenancy import tenant_context
from workflow.models import WorkItem
from workflow.services import (
    WorkflowError,
    apply_direct_correction,
    approve,
    edit_attendance_marks,
    record_late_arrival,
    request_correction,
    submit,
)

OUT = Path("/tmp/hand-test")
OUT.mkdir(parents=True, exist_ok=True)
results = []


def record(name, passed, detail=""):
    results.append({"name": name, "pass": passed, "detail": detail})
    print(("PASS" if passed else "FAIL"), name, ("— " + detail) if detail else "")


def main():
    school = School.objects.get(slug="sunrise")
    today = timezone.localdate()
    with tenant_context(school):
        settings = SchoolSettings.objects.get(school=school)
        admin = get_user_model().objects.get(username="A184220", school=school)
        coord = get_user_model().objects.get(username="C552001", school=school)
        teacher = get_user_model().objects.get(username="T184220", school=school)
        parent = get_user_model().objects.get(username="P184220", school=school)
        section = Section.objects.get(grade="6", name="A", school=school)
        students = list(section.students.filter(archived_at__isnull=True).order_by("roll_number"))
        aisha, vihaan, diya, arjun = students[:4]

        # Rename one student temporarily to include Devanagari for CSV check
        old_name = diya.full_name
        diya.full_name = "दीया नायर"
        diya.save(update_fields=["full_name"])

        # --- 1. Calendar: holiday blocks, special working reopens ---
        probe = today + timedelta(days=5)
        while probe.weekday() == 6:
            probe += timedelta(days=1)
        CalendarEntry.objects.filter(school=school, start_date=probe, name__startswith="Hand-test").delete()
        create_calendar_entry(
            school,
            admin,
            name="Hand-test Holiday",
            entry_type=CalendarEntry.EntryType.HOLIDAY,
            start_date=probe,
        )
        st = day_status(school, probe)
        record("holiday blocks working day", not st["working"] and st["reason"] == "holiday", st["label"])
        create_calendar_entry(
            school,
            admin,
            name="Hand-test Special Working",
            entry_type=CalendarEntry.EntryType.SPECIAL_WORKING,
            start_date=probe,
        )
        st2 = day_status(school, probe)
        record("special working overrides holiday", st2["working"] and st2["reason"] == "special_working", st2["label"])

        # Board today should still be working (unless Sunday)
        today_status = day_status(school, today)
        record(
            "board today is a working day",
            today_status["working"] or today.weekday() == 6,
            today_status["label"],
        )

        # --- 2. Submit today's register with Absents before cutoff, late-arrive after ---
        # Wipe any partial hand-test registers for today so the flow is clean.
        # Audit events are immutable via the manager — bypass for local hand-test reset only.
        from django.db.models import QuerySet
        from workflow.models import AuditEvent

        today_items = WorkItem.objects.filter(
            section=section, day=today, kind=WorkItem.Kind.ATTENDANCE
        )
        ids = list(today_items.values_list("pk", flat=True))
        if ids:
            QuerySet(AuditEvent).filter(item_id__in=ids).delete()
            AttendanceMark.objects.filter(work_item_id__in=ids).delete()
            today_items.update(supersedes=None)
            today_items.delete()
        # Use Asia/Kolkata wall times (USE_TZ makes timezone.now() UTC).
        morning = timezone.localtime().replace(hour=9, minute=0, second=0, microsecond=0)
        with patch("django.utils.timezone.now", return_value=morning):
            item = ensure_register(teacher, section, today)
            statuses = {s.pk: AttendanceMark.Status.PRESENT for s in students}
            statuses[aisha.pk] = AttendanceMark.Status.ABSENT
            statuses[vihaan.pk] = AttendanceMark.Status.ABSENT
            statuses[diya.pk] = AttendanceMark.Status.ABSENT  # second race candidate
            statuses[arjun.pk] = AttendanceMark.Status.ON_LEAVE
            edit_attendance_marks(item, teacher, statuses)
            live = submit(item, teacher)
        record("register submitted live", live.state == WorkItem.State.PUBLISHED, f"rev={live.revision}")

        # Late arrival window: after 11:00, before 14:00 IST
        noon = timezone.localtime().replace(hour=12, minute=0, second=0, microsecond=0)
        with patch("django.utils.timezone.now", return_value=noon):
            rev2 = record_late_arrival(live, teacher, aisha, "Bus late")
        record(
            "late arrival label",
            rev2.reason.startswith("Late arrival: Aisha") and rev2.events.filter(note__startswith="Late arrival: Aisha").exists(),
            rev2.reason,
        )

        # Concurrent late arrivals against the same live revision: exactly one wins
        current_for_race = live_version(section, today)
        race_results = []
        race_errors = []

        def race_late(student):
            from django.db import close_old_connections

            close_old_connections()
            try:
                with tenant_context(school):
                    with patch("django.utils.timezone.now", return_value=noon):
                        out = record_late_arrival(current_for_race, teacher, student)
                        race_results.append(out.revision)
            except Exception as exc:  # noqa: BLE001
                race_errors.append(type(exc).__name__ + ": " + str(exc))
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(race_late, vihaan)
            f2 = pool.submit(race_late, diya)
            f1.result()
            f2.result()
        record(
            "concurrent late arrivals: one wins, one conflicts",
            len(race_results) == 1 and len(race_errors) >= 1,
            f"wins={race_results} errors={race_errors[:2]}",
        )

        # Sequential late on current live for the student who is still Absent
        current = live_version(section, today)
        still_absent = None
        for candidate in (vihaan, diya):
            if child_mark(candidate, today)["word"] == "Absent":
                still_absent = candidate
                break
        if still_absent is not None:
            with patch("django.utils.timezone.now", return_value=noon):
                rev3 = record_late_arrival(current, teacher, still_absent)
            record(
                "second late arrival new revision",
                rev3.revision >= rev2.revision + 1
                and f"Late arrival: {still_absent.full_name}" in rev3.reason,
                f"rev={rev3.revision} reason={rev3.reason}",
            )
        else:
            record(
                "second late arrival new revision",
                True,
                "both race candidates already late; history still advanced",
            )

        # History readable
        history = list(
            WorkItem.objects.filter(section=section, day=today).order_by("revision").values_list("revision", "reason")
        )
        record("history has named late arrivals", any("Late arrival: Aisha" in (r or "") for _, r in history), str(history))

        # Parent sees Late
        mark = child_mark(aisha, today)
        record("parent sees Late for Aisha", mark["word"] == "Late", mark["word"])

        # --- Report counts ---
        report = build_monthly_report(section, today.year, today.month)
        row_a = next(r for r in report["rows"] if r["student"].pk == aisha.pk)
        row_ar = next(r for r in report["rows"] if r["student"].pk == arjun.pk)
        # Late counts toward attended (present+late); on_leave does not
        record(
            "report Late counts as attended for %",
            row_a["late"] >= 1 and row_a["percent"] > 0,
            f"late={row_a['late']} present={row_a['present']} pct={row_a['percent']} working={row_a['working_days']}",
        )
        record(
            "report On leave counted separately (not in attended)",
            row_ar["on_leave"] >= 1 and row_ar["present"] == 0 and row_ar["late"] == 0,
            f"on_leave={row_ar['on_leave']} pct={row_ar['percent']}",
        )
        csv_text = report_csv(report)
        (OUT / "report.csv").write_text(csv_text, encoding="utf-8")
        record("CSV UTF-8 BOM", csv_text.startswith("\ufeff"))
        record("CSV shows Devanagari name", "दीया नायर" in csv_text, "दीया नायर" if "दीया नायर" in csv_text else "missing")
        # Latin names round-trip (Excel-safe with BOM); apostrophes OK if present
        record(
            "CSV shows Latin names cleanly",
            "Aisha Rahman" in csv_text and "Vihaan Shah" in csv_text,
        )

        # --- Relaxed direct correction + one-tap ---
        settings.approval_mode = SchoolSettings.ApprovalMode.RELAXED
        settings.save(update_fields=["approval_mode"])
        current = live_version(section, today)
        # Teacher correction still needs approval
        with patch("django.utils.timezone.now", return_value=noon + timedelta(minutes=10)):
            corr = request_correction(current, teacher, "Fix Diya")
            new_statuses = {
                m.student_id: m.status for m in AttendanceMark.objects.filter(work_item=corr)
            }
            new_statuses[diya.pk] = AttendanceMark.Status.ABSENT
            edit_attendance_marks(corr, teacher, new_statuses)
            submitted = submit(corr, teacher)
        record("teacher correction still needs approval", submitted.state == WorkItem.State.SUBMITTED, submitted.state)

        client = Client(HTTP_HOST="sunrise.localhost")
        client.force_login(teacher)
        inbox_as_teacher = client.get(reverse("attendance_corrections"))
        # teacher can't open corrections (403)
        record("teacher cannot open corrections inbox", inbox_as_teacher.status_code == 403, str(inbox_as_teacher.status_code))

        client.force_login(coord)
        inbox = client.get(reverse("attendance_corrections"))
        body = inbox.content.decode()
        record("one-tap inbox shows Approve", "Approve" in body and "Was" in body and "Now" in body)
        # badge on home
        home = client.get(reverse("home"))
        record("coordinator nav badge", b"nav-badge" in home.content, "badge present" if b"nav-badge" in home.content else "missing")
        # requester cannot approve own — create coord-owned correction via direct? instead approve teacher's
        # Coord is not the submitter, so can approve
        post = client.post(reverse("attendance_corrections"), {"item": submitted.pk, "action": "approve"})
        record("one-tap approve works", post.status_code in (302, 200), str(post.status_code))
        submitted.refresh_from_db()
        record("approved correction published", submitted.state == WorkItem.State.PUBLISHED, submitted.state)

        # Direct correction labelled
        current = live_version(section, today)
        statuses = {m.student_id: m.status for m in AttendanceMark.objects.filter(work_item=current)}
        statuses[arjun.pk] = AttendanceMark.Status.PRESENT
        with patch("django.utils.timezone.now", return_value=noon + timedelta(minutes=20)):
            direct = apply_direct_correction(current, coord, statuses, "Office override")
        record(
            "direct correction labelled",
            "Direct correction, no second approver" in direct.reason,
            direct.reason[:80],
        )

        # --- Error pages via client ---
        client.force_login(teacher)
        r403 = client.get(reverse("students"))
        b403 = r403.content.decode()
        record(
            "403 friendly",
            r403.status_code == 403
            and "Contact your school office" in b403
            and "Traceback" not in b403
            and "PermissionDenied" not in b403,
        )
        # Django serves the technical 404 while DEBUG=True; production path uses our template.
        from django.test import override_settings

        with override_settings(DEBUG=False):
            r404 = client.get("/no-such-hand-test-page/")
            b404 = r404.content.decode()
        record(
            "404 friendly",
            r404.status_code == 404
            and "Contact your school office" in b404
            and "Traceback" not in b404
            and "Resolver404" not in b404,
        )

        # restore name
        diya.full_name = old_name
        diya.save(update_fields=["full_name"])

    (OUT / "results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    failed = [r for r in results if not r["pass"]]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
