"""Move AttendanceSheet rows onto attendance WorkItems, then drop the sheet table.

Forward: each sheet becomes a published WorkItem (revision 1). Marks point at that
item. submitted_by / submitted_at carry over when known. late_entry stays false.

Reverse: rebuilds a sheet per live published attendance item and points marks back
at the sheet. Correction revisions and draft items without a live sibling are kept
as WorkItems; their marks are removed on reverse because a sheet has no revision.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.utils import timezone


def forwards(apps, schema_editor):
    AttendanceSheet = apps.get_model("school", "AttendanceSheet")
    AttendanceMark = apps.get_model("school", "AttendanceMark")
    WorkItem = apps.get_model("workflow", "WorkItem")
    AuditEvent = apps.get_model("workflow", "AuditEvent")

    for sheet in AttendanceSheet.objects.all().iterator():
        title = f"Class register · {sheet.day.isoformat()}"
        section = sheet.section
        if section is not None:
            grade = getattr(section, "grade", "")
            name = getattr(section, "name", "")
            title = f"Class {grade} {name} · {sheet.day.isoformat()}"
        owner_id = sheet.submitted_by_id
        if owner_id is None:
            # Prefer the class teacher login, else any school admin.
            Teacher = apps.get_model("school", "Teacher")
            User = apps.get_model("school", "User")
            if section is not None and section.class_teacher_id:
                teacher = Teacher.objects.filter(pk=section.class_teacher_id).first()
                if teacher is not None:
                    owner_id = teacher.user_id
            if owner_id is None:
                admin = (
                    User.objects.filter(school_id=sheet.school_id, role="admin")
                    .order_by("pk")
                    .first()
                )
                if admin is None:
                    continue
                owner_id = admin.pk
        item = WorkItem.objects.create(
            school_id=sheet.school_id,
            kind="attendance",
            title=title,
            section_id=sheet.section_id,
            day=sheet.day,
            late_entry=False,
            state="published",
            revision=1,
            lock_version=0,
            created_by_id=owner_id,
            submitted_by_id=sheet.submitted_by_id or owner_id,
            submitted_at=sheet.submitted_at,
            published_by_id=sheet.submitted_by_id or owner_id,
            published_at=sheet.submitted_at,
            edit_until=None,
            reason="",
            created_at=sheet.submitted_at or timezone.now(),
            updated_at=sheet.submitted_at or timezone.now(),
        )
        AuditEvent.objects.create(
            school_id=sheet.school_id,
            item_id=item.pk,
            actor_id=sheet.submitted_by_id,
            action="create",
            state_before="",
            state_after="published",
            note="Migrated from the Phase 1 attendance sheet.",
            old_value=None,
            new_value={"title": title, "state": "published", "revision": 1, "day": sheet.day.isoformat()},
            at=sheet.submitted_at or timezone.now(),
        )
        AttendanceMark.objects.filter(sheet_id=sheet.pk).update(work_item_id=item.pk)


def backwards(apps, schema_editor):
    AttendanceSheet = apps.get_model("school", "AttendanceSheet")
    AttendanceMark = apps.get_model("school", "AttendanceMark")
    WorkItem = apps.get_model("workflow", "WorkItem")

    live = WorkItem.objects.filter(
        kind="attendance",
        state="published",
        superseded_at__isnull=True,
        day__isnull=False,
    )
    for item in live.iterator():
        sheet = AttendanceSheet.objects.create(
            school_id=item.school_id,
            section_id=item.section_id,
            day=item.day,
            submitted_at=item.submitted_at or item.published_at or timezone.now(),
            submitted_by_id=item.submitted_by_id,
        )
        AttendanceMark.objects.filter(work_item_id=item.pk).update(sheet_id=sheet.pk, work_item_id=None)
    # Marks on drafts / corrections cannot map onto a sheet.
    AttendanceMark.objects.filter(sheet_id__isnull=True).delete()


class Migration(migrations.Migration):
    # RunPython inserts into workflow_workitem, then later ops alter FKs on that
    # table. On PostgreSQL those DDL statements fail inside one transaction with
    # "pending trigger events"; commit between steps.
    atomic = False

    dependencies = [
        ("school", "0004_phase2b_multischool"),
        ("workflow", "0004_attendance_day"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="attendancemark",
            name="work_item",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="attendance_marks",
                to="workflow.workitem",
            ),
        ),
        migrations.AlterField(
            model_name="attendancemark",
            name="status",
            field=models.CharField(
                choices=[
                    ("present", "Present"),
                    ("absent", "Absent"),
                    ("late", "Late"),
                    ("on_leave", "On leave"),
                ],
                max_length=16,
            ),
        ),
        migrations.AlterField(
            model_name="attendancemark",
            name="sheet",
            field=models.ForeignKey(
                null=True,
                blank=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="marks",
                to="school.attendancesheet",
            ),
        ),
        migrations.RunPython(forwards, backwards),
        migrations.AlterField(
            model_name="attendancemark",
            name="work_item",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="attendance_marks",
                to="workflow.workitem",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="attendancemark",
            name="one_attendance_mark_per_student",
        ),
        migrations.RemoveField(
            model_name="attendancemark",
            name="sheet",
        ),
        migrations.DeleteModel(
            name="AttendanceSheet",
        ),
        migrations.AddConstraint(
            model_name="attendancemark",
            constraint=models.UniqueConstraint(
                fields=("school", "work_item", "student"),
                name="one_attendance_mark_per_student_on_item",
            ),
        ),
    ]
