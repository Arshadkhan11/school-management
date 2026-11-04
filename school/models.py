import calendar
from datetime import date, timedelta

from django.contrib.auth.models import AbstractUser, UnicodeUsernameValidator
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from .tenancy import AppendOnlyMixin, AppendOnlyQuerySet, TenantManager, TenantModel, UnscopedManager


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


def add_months(start, months):
    month_index = start.month - 1 + months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


class School(models.Model):
    class Status(models.TextChoices):
        TRIAL = "trial", "Trial"
        ACTIVE = "active", "Active"
        SUSPENDED = "suspended", "Suspended"
        CANCELLED = "cancelled", "Cancelled"

    class Access(models.TextChoices):
        FULL = "full", "Full"
        READ_ONLY = "read_only", "Read only"
        BLOCKED = "blocked", "Blocked"

    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=40, unique=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.TRIAL)
    trial_ends_at = models.DateField(null=True, blank=True)
    paid_until = models.DateField(null=True, blank=True)
    grace_days = models.PositiveIntegerField(default=14)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def access_state(self, today=None):
        """full, read_only, or blocked. One place decides what the school may do."""
        today = today or timezone.localdate()
        if self.status in (self.Status.SUSPENDED, self.Status.CANCELLED):
            return self.Access.BLOCKED
        if self.paid_until:
            covered_until = self.paid_until
        elif self.status == self.Status.TRIAL and self.trial_ends_at:
            covered_until = self.trial_ends_at
        else:
            return self.Access.BLOCKED
        if today <= covered_until and self.status in (self.Status.ACTIVE, self.Status.TRIAL):
            return self.Access.FULL
        grace_end = covered_until + timedelta(days=self.grace_days)
        if today <= grace_end:
            return self.Access.READ_ONLY
        return self.Access.BLOCKED

    def extend_paid_until(self, months, today=None):
        """New paid_until, counting from the later of today and the current paid_until."""
        today = today or timezone.localdate()
        anchor = self.paid_until if self.paid_until and self.paid_until > today else today
        return add_months(anchor, months)


class SchoolSettings(TenantModel):
    """One row per school. attendance_edit_cutoff is local time."""

    attendance_edit_cutoff = models.TimeField(default="11:00")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["school"], name="one_settings_row_per_school"),
        ]

    def __str__(self):
        return f"Settings for {self.school_id}"


class SubscriptionPaymentQuerySet(AppendOnlyQuerySet):
    pass


class SubscriptionPaymentManager(TenantManager):
    queryset_class = SubscriptionPaymentQuerySet


class SubscriptionPayment(AppendOnlyMixin, TenantModel):
    """A payment the tech team recorded by hand. Rows are never edited."""

    amount = models.DecimalField(max_digits=10, decimal_places=2)
    paid_on = models.DateField()
    period_start = models.DateField()
    period_end = models.DateField()
    reference = models.CharField(max_length=120)
    recorded_by = models.ForeignKey(
        "school.User",
        null=True,
        on_delete=models.PROTECT,
        related_name="payments_recorded",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = SubscriptionPaymentManager()
    unscoped = UnscopedManager.from_queryset(SubscriptionPaymentQuerySet)()

    class Meta:
        ordering = ["-paid_on", "-pk"]

    def __str__(self):
        return f"{self.reference} ({self.amount})"


class User(AbstractUser):
    class Role(models.TextChoices):
        PLATFORM_SUPERUSER = "platform_superuser", "Platform superuser"
        PLATFORM_SUPPORT = "platform_support", "Platform support"
        ADMIN = "admin", "Admin"
        COORDINATOR = "coordinator", "Coordinator"
        MANAGEMENT = "management", "Management"
        TEACHER = "teacher", "Teacher"
        PARENT = "parent", "Parent"

    PLATFORM_ROLES = (Role.PLATFORM_SUPERUSER, Role.PLATFORM_SUPPORT)
    SCHOOL_ROLES = (Role.ADMIN, Role.COORDINATOR, Role.MANAGEMENT, Role.TEACHER, Role.PARENT)

    username = models.CharField(
        max_length=150,
        validators=[UnicodeUsernameValidator()],
    )
    # Globally unique stand-in. Django requires USERNAME_FIELD to be unique,
    # and a school username is only unique inside that school.
    login_id = models.CharField(max_length=200, unique=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    full_name = models.CharField(max_length=120, blank=True)
    role = models.CharField(max_length=32, choices=Role.choices)
    school = models.ForeignKey(
        School,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="users",
    )
    must_change_password = models.BooleanField(default=False)
    can_record_payment = models.BooleanField(default=False)

    USERNAME_FIELD = "login_id"
    REQUIRED_FIELDS = []

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "username"],
                name="unique_username_per_school",
            ),
            models.UniqueConstraint(
                fields=["username"],
                condition=models.Q(school__isnull=True),
                name="unique_platform_username",
            ),
            models.CheckConstraint(
                name="school_required_unless_platform",
                check=(
                    models.Q(role__in=["platform_superuser", "platform_support"], school__isnull=True)
                    | models.Q(
                        role__in=["admin", "coordinator", "management", "teacher", "parent"],
                        school__isnull=False,
                    )
                ),
            ),
        ]

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.strip().lower()
        if self.pk:
            previous = User.objects.filter(pk=self.pk).values_list("username", flat=True).first()
            if previous and previous != self.username:
                raise ValidationError("Usernames cannot be changed.")
        if self.school_id:
            slug = self.school.slug
        else:
            slug = "platform"
        self.login_id = f"{slug}:{self.username}"
        super().save(*args, **kwargs)

    def get_full_name(self):
        return self.full_name

    def get_short_name(self):
        name = (self.full_name or "").strip()
        return name.split()[0] if name else "there"

    def __str__(self):
        return self.full_name or self.username

    @property
    def is_platform_user(self):
        return self.role in self.PLATFORM_ROLES


class SecurityEventQuerySet(AppendOnlyQuerySet):
    pass


class SecurityEventManager(models.Manager):
    """School-scoped. Raises when no school is set, same rule as tenant models."""

    def get_queryset(self):
        from .tenancy import TenantNotSet, current_school

        school = current_school()
        if school is None:
            raise TenantNotSet(
                "No school is set. Use tenant_context(school) or the unscoped manager."
            )
        return SecurityEventQuerySet(self.model, using=self._db).filter(school=school)


class SecurityEvent(AppendOnlyMixin, models.Model):
    """Login and access changes. School is null for the platform host."""

    class Action(models.TextChoices):
        LOGIN_FAILED = "login_failed", "Login failed"
        LOGIN_SUCCEEDED = "login_succeeded", "Login succeeded"
        LOCKOUT = "lockout", "Locked out"
        PASSWORD_RESET = "password_reset", "Password reset"
        USER_DEACTIVATED = "user_deactivated", "User deactivated"
        USER_REACTIVATED = "user_reactivated", "User reactivated"
        USER_CREATED = "user_created", "User created"
        OTP_RESET = "otp_reset", "Two-factor reset"

    school = models.ForeignKey(
        School,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="security_events",
    )
    actor = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="security_actions",
    )
    username = models.CharField(max_length=150, blank=True)
    action = models.CharField(max_length=32, choices=Action.choices)
    ip_address = models.CharField(max_length=64, blank=True)
    note = models.CharField(max_length=200, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    objects = SecurityEventManager()
    unscoped = UnscopedManager.from_queryset(SecurityEventQuerySet)()

    class Meta:
        ordering = ["-at", "-pk"]
        indexes = [models.Index(fields=["school", "at"])]

    def __str__(self):
        return f"{self.action} {self.username}"


def _same(expected, other, label):
    if other is not None and getattr(other, "school_id", None) not in (None, expected):
        raise ValidationError(f"{label} belongs to a different school.")


class Teacher(TenantModel):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="teacher_profile")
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

    def check_same_school(self):
        _same(self.school_id, self.user, "The teacher login")

    def __str__(self):
        return self.user.full_name


class Section(TenantModel):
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
        indexes = [models.Index(fields=["school", "grade_sort", "name"])]
        ordering = ["grade_sort", "name"]

    def check_same_school(self):
        _same(self.school_id, self.class_teacher, "The class teacher")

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


class Student(TenantModel):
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
        indexes = [models.Index(fields=["school", "full_name"])]
        ordering = ["full_name"]

    def check_same_school(self):
        _same(self.school_id, self.section, "The section")

    def __str__(self):
        return self.full_name


class AttendanceSheet(TenantModel):
    """One class register for one school day. Saving it means the class has sent attendance."""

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
                fields=["school", "section", "day"],
                name="one_attendance_sheet_per_section_per_day",
            )
        ]
        indexes = [models.Index(fields=["school", "day"])]
        ordering = ["-day", "section__grade_sort", "section__name"]

    def check_same_school(self):
        _same(self.school_id, self.section, "The section")
        _same(self.school_id, self.submitted_by, "The person who sent the register")

    def __str__(self):
        return f"{self.section} on {self.day}"


class AttendanceMark(TenantModel):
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
                fields=["school", "sheet", "student"],
                name="one_attendance_mark_per_student",
            )
        ]

    def check_same_school(self):
        _same(self.school_id, self.sheet, "The register")
        _same(self.school_id, self.student, "The student")

    def __str__(self):
        return f"{self.student} {self.status}"


class ParentLink(TenantModel):
    parent = models.ForeignKey(User, on_delete=models.CASCADE, related_name="child_links")
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="parent_links")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "parent", "student"],
                name="unique_parent_student",
            )
        ]

    def check_same_school(self):
        _same(self.school_id, self.parent, "The parent login")
        _same(self.school_id, self.student, "The child")

    def __str__(self):
        return f"{self.parent} → {self.student}"
