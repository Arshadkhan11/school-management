#!/usr/bin/env python3
"""Seed one large school and time a morning-rush workload.

Usage (Postgres recommended):

  DATABASE_URL=postgres://… DJANGO_DEBUG=1 \\
    .venv/bin/python scripts/load_morning_rush.py

Creates (or reuses) school slug ``loadtest`` with 10 sections, 40 teachers,
and 300 students, then times:

- 40 teachers saving/submitting attendance for a section
- 300 parents opening the home page

Prints response timings and the slowest SQL statements captured via
django.db.connection.queries (DEBUG must be on for query capture).
"""

from __future__ import annotations

import os
import statistics
import sys
import time
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "karobapaar.settings")
os.environ.setdefault("DJANGO_DEBUG", "1")

import django

django.setup()

from django.conf import settings
from django.db import connection, reset_queries
from django.test import Client
from django.utils import timezone

from school.models import ParentLink, School, SchoolSettings, Section, Student, Teacher, User
from school.tenancy import tenant_context
from workflow.models import WorkItem
from workflow.services import create_item, edit_attendance_marks, submit

def _load_test_password() -> str:
    """Password for synthetic load-test accounts — never hardcode; require env."""
    password = (os.environ.get("LOAD_TEST_PASSWORD") or "").strip()
    if len(password) < 10:
        raise SystemExit(
            "Set LOAD_TEST_PASSWORD in the environment (min 10 characters). "
            "Do not commit that value."
        )
    return password


def _make_user(school, name, email, role, username, password):
    user = User(
        school=school,
        full_name=name,
        email=email,
        role=role,
        username=username,
        must_change_password=False,
    )
    user.set_password(password)
    user.save()
    return user


def _make_teacher(school, name, email, code, password):
    # code like LT-001 → username TL001
    suffix = code.split("-")[-1]
    user = _make_user(school, name, email, User.Role.TEACHER, f"TL{suffix}", password)
    return Teacher.objects.create(user=user, school=school, employee_code=code, phone="9000000999")


def ensure_school(password):
    school, _ = School.objects.get_or_create(
        slug="loadtest",
        defaults={
            "name": "Load Test School",
            "status": School.Status.ACTIVE,
            "paid_until": timezone.localdate() + timedelta(days=90),
            "grace_days": 14,
        },
    )
    if not school.paid_until:
        school.paid_until = timezone.localdate() + timedelta(days=90)
        school.save(update_fields=["paid_until"])

    with tenant_context(school):
        SchoolSettings.objects.get_or_create(school=school)
        teachers = list(Teacher.objects.filter(school=school))
        sections = list(Section.objects.filter(school=school, archived_at__isnull=True))
        students = list(Student.objects.filter(school=school, archived_at__isnull=True))
        if len(teachers) >= 40 and len(sections) >= 10 and len(students) >= 300:
            print(
                f"Reusing loadtest (teachers={len(teachers)} "
                f"sections={len(sections)} students={len(students)})"
            )
            return school

        print("Seeding loadtest school…")
        while len(teachers) < 40:
            n = len(teachers) + 1
            teachers.append(
                _make_teacher(school, f"Teacher {n}", f"t{n}@load.test", f"LT-{n:03d}", password)
            )
        while len(sections) < 10:
            n = len(sections) + 1
            sections.append(
                Section.objects.create(
                    school=school,
                    grade=str(5 + (n % 5)),
                    name=chr(64 + n),
                    class_teacher=teachers[n - 1],
                )
            )
        # Wipe partial seed so reruns are clean.
        if students or ParentLink.objects.filter(school=school).exists():
            ParentLink.objects.filter(school=school).delete()
            Student.objects.filter(school=school).delete()
            User.objects.filter(school=school, role=User.Role.PARENT).delete()
            students = []
        for n in range(1, 301):
            section = sections[(n - 1) % 10]
            roll = str(((n - 1) // 10) + 1)  # 30 unique rolls per section
            student = Student.objects.create(
                school=school,
                section=section,
                full_name=f"Student {n}",
                admission_number=f"LTADM-{n:04d}",
                roll_number=roll,
                guardian_name="Guardian",
                guardian_phone="9000000888",
            )
            students.append(student)
            parent = _make_user(
                school,
                f"Parent {n}",
                f"p{n}@load.test",
                User.Role.PARENT,
                f"LP{n:05d}",
                password,
            )
            ParentLink.objects.get_or_create(school=school, parent=parent, student=student)
        print(
            f"Seeded teachers={Teacher.objects.filter(school=school).count()} "
            f"sections={Section.objects.filter(school=school).count()} "
            f"students={Student.objects.filter(school=school).count()}"
        )
    return school


def _ms(started):
    return (time.perf_counter() - started) * 1000


def time_requests(label, times):
    times = sorted(times)
    print(
        f"{label}: n={len(times)} "
        f"p50={statistics.median(times):.1f}ms "
        f"p95={times[max(0, int(len(times) * 0.95) - 1)]:.1f}ms "
        f"max={times[-1]:.1f}ms"
    )


def slowest(queries, n=15):
    ranked = sorted(queries, key=lambda q: float(q["time"]), reverse=True)[:n]
    for q in ranked:
        sql = " ".join(q["sql"].split())
        if len(sql) > 180:
            sql = sql[:177] + "…"
        print(f"  {float(q['time'])*1000:.1f}ms  {sql}")


def main():
    if not settings.DEBUG:
        print("Set DJANGO_DEBUG=1 so connection.queries is populated.", file=sys.stderr)
        sys.exit(2)
    password = _load_test_password()
    school = ensure_school(password)
    host = f"{school.slug}.localhost"
    day = timezone.localdate()

    with tenant_context(school):
        sections = list(
            Section.objects.filter(school=school, archived_at__isnull=True)
            .select_related("class_teacher__user")
            .order_by("pk")[:10]
        )
        all_teachers = list(Teacher.objects.filter(school=school).select_related("user")[:40])
        parents = list(User.objects.filter(school=school, role=User.Role.PARENT).order_by("pk")[:300])

    # Prefer class teachers for each section; remaining teachers open attendance home.
    att_times = []
    reset_queries()
    class_pairs = [(s.class_teacher, s) for s in sections if s.class_teacher_id]
    used = {t.pk for t, _ in class_pairs}
    extras = [(t, class_pairs[i % len(class_pairs)][1]) for i, t in enumerate(all_teachers) if t.pk not in used]
    for teacher, section in class_pairs + extras:
        client = Client(HTTP_HOST=host)
        client.force_login(teacher.user)
        started = time.perf_counter()
        is_class_teacher = section.class_teacher_id == teacher.pk
        with tenant_context(school):
            if is_class_teacher:
                item = WorkItem.objects.filter(
                    school=school,
                    kind=WorkItem.Kind.ATTENDANCE,
                    section=section,
                    day=day,
                    supersedes__isnull=True,
                ).first()
                if item is None:
                    item = create_item(
                        actor=teacher.user,
                        owner=teacher.user,
                        school=school,
                        kind=WorkItem.Kind.ATTENDANCE,
                        title=f"Attendance {section}",
                        section=section,
                        day=day,
                    )
                students = list(
                    Student.objects.filter(
                        school=school, section=section, archived_at__isnull=True
                    )
                )
                marks = {s.pk: "present" for s in students}
                try:
                    edit_attendance_marks(item, teacher.user, marks)
                except Exception as exc:
                    print(f"warn edit: {exc}")
                try:
                    submit(item, teacher.user)
                except Exception as exc:
                    print(f"warn submit: {exc}")
                page = client.get(f"/attendance/{section.pk}/{day.isoformat()}/")
            else:
                page = client.get("/attendance/")
        att_times.append(_ms(started))
        if page.status_code not in (200, 302, 403):
            print(f"warn attendance HTTP {page.status_code} teacher={teacher.pk}")
    att_queries = list(connection.queries)

    parent_times = []
    reset_queries()
    for parent in parents:
        client = Client(HTTP_HOST=host)
        client.force_login(parent)
        started = time.perf_counter()
        home = client.get("/")
        parent_times.append(_ms(started))
        if home.status_code not in (200, 302):
            print(f"warn parent home HTTP {home.status_code}")
    parent_queries = list(connection.queries)

    time_requests("attendance_teacher_submit", att_times)
    time_requests("parent_home", parent_times)
    print(f"\nSlowest SQL during attendance rush ({len(att_queries)} queries):")
    slowest(att_queries)
    print(f"\nSlowest SQL during parent rush ({len(parent_queries)} queries):")
    slowest(parent_queries)


if __name__ == "__main__":
    main()
