from django.contrib.auth.models import AbstractUser, UnicodeUsernameValidator
from django.db import models


def grade_sort_value(grade):
    """Sort nursery classes first, then numbered classes, then anything else."""
    label = (grade or "").strip().upper()
    special = {"NURSERY": -1, "LKG": 0, "UKG": 1}
    if label in special:
        return special[label]
    try:
        return 10 + int(label)
    except ValueError:
        return 1000


class School(models.Model):
    name = models.CharField(max_length=120)

    def __str__(self):
        return self.name


class User(AbstractUser):
    class Role(models.TextChoices):
        ADMIN = "admin", "Admin"
        COORDINATOR = "coordinator", "Coordinator"
        TEACHER = "teacher", "Teacher"
        PARENT = "parent", "Parent"

    username = models.CharField(
        max_length=254,
        unique=True,
        validators=[UnicodeUsernameValidator()],
    )
    email = models.EmailField(unique=True)
    full_name = models.CharField(max_length=120, blank=True)
    role = models.CharField(max_length=20, choices=Role.choices, blank=True)
    school = models.ForeignKey(
        School,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="users",
    )

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.strip().lower()
            self.username = self.email
        super().save(*args, **kwargs)

    def get_full_name(self):
        return self.full_name

    def get_short_name(self):
        name = (self.full_name or "").strip()
        return name.split()[0] if name else "there"

    def __str__(self):
        return self.full_name or self.email


class Teacher(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="teacher_profile")
    school = models.ForeignKey(School, on_delete=models.CASCADE, related_name="teachers")
    employee_code = models.CharField(max_length=32)
    phone = models.CharField(max_length=20, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "employee_code"],
                name="unique_employee_code_per_school",
            )
        ]
        ordering = ["user__full_name"]

    def __str__(self):
        return self.user.full_name


class Section(models.Model):
    school = models.ForeignKey(School, on_delete=models.CASCADE, related_name="sections")
    grade = models.CharField(max_length=16)
    name = models.CharField(max_length=16)
    grade_sort = models.IntegerField(default=0, editable=False)
    class_teacher = models.ForeignKey(
        Teacher,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="class_sections",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "grade", "name"],
                name="unique_section_in_school",
            )
        ]
        ordering = ["grade_sort", "name"]

    def save(self, *args, **kwargs):
        self.grade = (self.grade or "").strip()
        self.name = (self.name or "").strip()
        self.grade_sort = grade_sort_value(self.grade)
        super().save(*args, **kwargs)

    @property
    def label(self):
        return f"Class {self.grade} {self.name}"

    def __str__(self):
        return self.label


class Student(models.Model):
    school = models.ForeignKey(School, on_delete=models.CASCADE, related_name="students")
    section = models.ForeignKey(Section, on_delete=models.PROTECT, related_name="students")
    full_name = models.CharField(max_length=120)
    admission_number = models.CharField(max_length=32)
    roll_number = models.CharField(max_length=16)
    guardian_name = models.CharField(max_length=120, blank=True)
    guardian_phone = models.CharField(max_length=20, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "admission_number"],
                name="unique_admission_in_school",
            ),
            models.UniqueConstraint(
                fields=["section", "roll_number"],
                name="unique_roll_in_section",
            ),
        ]
        ordering = ["full_name"]

    def __str__(self):
        return self.full_name


class AttendanceSheet(models.Model):
    """One class register for one school day. Saving it means the class has sent attendance."""

    school = models.ForeignKey(School, on_delete=models.CASCADE, related_name="attendance_sheets")
    section = models.ForeignKey(Section, on_delete=models.CASCADE, related_name="attendance_sheets")
    day = models.DateField()
    submitted_at = models.DateTimeField()
    submitted_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="attendance_sheets",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["section", "day"],
                name="one_attendance_sheet_per_section_per_day",
            )
        ]
        ordering = ["-day", "section__grade_sort", "section__name"]

    def __str__(self):
        return f"{self.section} on {self.day}"


class AttendanceMark(models.Model):
    class Status(models.TextChoices):
        PRESENT = "present", "Present"
        ABSENT = "absent", "Absent"
        LATE = "late", "Late"

    sheet = models.ForeignKey(AttendanceSheet, on_delete=models.CASCADE, related_name="marks")
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="attendance_marks")
    status = models.CharField(max_length=16, choices=Status.choices)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["sheet", "student"],
                name="one_attendance_mark_per_student",
            )
        ]

    def __str__(self):
        return f"{self.student} {self.status}"


class ParentLink(models.Model):
    parent = models.ForeignKey(User, on_delete=models.CASCADE, related_name="child_links")
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="parent_links")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["parent", "student"],
                name="unique_parent_student",
            )
        ]

    def __str__(self):
        return f"{self.parent} → {self.student}"
