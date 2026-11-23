# Attendance registers hang off WorkItem: one per section per day per revision.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("school", "0004_phase2b_multischool"),
        ("workflow", "0003_workitem_lock_version"),
    ]

    operations = [
        migrations.AddField(
            model_name="workitem",
            name="day",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="workitem",
            name="late_entry",
            field=models.BooleanField(default=False),
        ),
        migrations.AddIndex(
            model_name="workitem",
            index=models.Index(
                fields=["school", "section", "day", "kind"],
                name="workflow_attendance_day",
            ),
        ),
        migrations.AddConstraint(
            model_name="workitem",
            constraint=models.UniqueConstraint(
                condition=models.Q(("kind", "attendance"), ("day__isnull", False)),
                fields=("school", "section", "day", "revision"),
                name="one_attendance_revision_per_section_day",
            ),
        ),
    ]
