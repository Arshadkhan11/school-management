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


def default_weekly_offs():
    """Sunday only (Python weekday 6)."""
    return [6]


class SchoolSettings(TenantModel):
    """One row per school. Times are local (Asia/Kolkata by default)."""

    class ApprovalMode(models.TextChoices):
        STRICT = "strict", "Strict"
        RELAXED = "relaxed", "Relaxed"

    attendance_edit_cutoff = models.TimeField(default="11:00")
    late_arrival_until = models.TimeField(default="14:00")
    approval_mode = models.CharField(
        max_length=20,
        choices=ApprovalMode.choices,
        default=ApprovalMode.STRICT,
    )
    # Python weekday numbers: Monday=0 … Sunday=6.
    weekly_offs = models.JSONField(default=default_weekly_offs)
    # How far back a parent/teacher may apply leave for past working days.
    leave_past_days_window = models.PositiveIntegerField(default=7)
    # Phase 8a notification email caps (per calendar day, Asia/Kolkata).
    notify_email_daily_cap = models.PositiveIntegerField(default=2000)
    notify_email_per_user_daily_cap = models.PositiveIntegerField(default=50)
    # AI questions the whole school may ask in a calendar month. 0 keeps AI off.
    ai_monthly_questions = models.PositiveIntegerField(default=0, db_default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["school"], name="one_settings_row_per_school"),
        ]

    def __str__(self):
        return f"Settings for {self.school_id}"

    def weekly_off_weekdays(self):
        values = self.weekly_offs if isinstance(self.weekly_offs, list) else default_weekly_offs()
        cleaned = []
        for item in values:
            try:
                day = int(item)
            except (TypeError, ValueError):
                continue
            if 0 <= day <= 6 and day not in cleaned:
                cleaned.append(day)
        return cleaned or default_weekly_offs()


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
    # Set when a school person (or parent login) is archived. History is kept.
    archived_at = models.DateTimeField(null=True, blank=True)

    @property
    def is_archived(self):
        return self.archived_at is not None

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
    archived_at = models.DateTimeField(null=True, blank=True)

    @property
    def is_archived(self):
        return self.archived_at is not None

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
    archived_at = models.DateTimeField(null=True, blank=True)

    @property
    def is_archived(self):
        return self.archived_at is not None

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
    archived_at = models.DateTimeField(null=True, blank=True)
    # Phase 9b data-rights: soft-delete / purge markers (personal fields cleared on purge).
    deletion_hold_until = models.DateTimeField(null=True, blank=True)
    personal_data_purged_at = models.DateTimeField(null=True, blank=True)
    dispute_open = models.BooleanField(default=False)

    @property
    def is_archived(self):
        return self.archived_at is not None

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


# WorkItem.reason prefix when a register exists only to record approved leave.
# Other students have no mark rows ("Not marked"); they are excluded from % for that day.
LEAVE_ONLY_REASON = "Not taken (opened for leave only)"


def is_leave_only_register(item):
    return bool(item and (getattr(item, "reason", None) or "").startswith(LEAVE_ONLY_REASON))


class AttendanceMark(TenantModel):
    """One student's mark on an attendance WorkItem (kind=attendance)."""

    class Status(models.TextChoices):
        PRESENT = "present", "Present"
        ABSENT = "absent", "Absent"
        LATE = "late", "Late"
        ON_LEAVE = "on_leave", "On leave"

    work_item = models.ForeignKey(
        "workflow.WorkItem",
        on_delete=models.CASCADE,
        related_name="attendance_marks",
    )
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="attendance_marks")
    status = models.CharField(max_length=16, choices=Status.choices)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "work_item", "student"],
                name="one_attendance_mark_per_student_on_item",
            )
        ]

    def check_same_school(self):
        _same(self.school_id, self.work_item, "The register")
        _same(self.school_id, self.student, "The student")

    def __str__(self):
        return f"{self.student} {self.status}"


class Period(TenantModel):
    """Shared bell times for the whole school. Breaks are not assignable."""

    number = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=64)
    start_time = models.TimeField()
    end_time = models.TimeField()
    is_break = models.BooleanField(default=False)

    class BreakType(models.TextChoices):
        TEA = "tea", "Tea break"
        LUNCH = "lunch", "Lunch break"
        OTHER = "other", "Other break"

    # Blank for a class. db_default keeps the previous app image able to insert rows.
    break_type = models.CharField(
        max_length=10, choices=BreakType.choices, blank=True, default="", db_default=""
    )
    # Set when the period is taken off the school day but old timetables still point at it.
    archived_at = models.DateTimeField(null=True, blank=True)

    @property
    def kind_label(self):
        if not self.is_break:
            return "Class"
        return self.get_break_type_display() or "Break"

    class Meta:
        ordering = ["number", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["school", "number"],
                name="unique_period_number_per_school",
            )
        ]

    def __str__(self):
        return self.name


class Subject(TenantModel):
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=32)
    # Set when the school stops teaching it but old timetables or marks still point at it.
    archived_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["school", "code"],
                name="unique_subject_code_per_school",
            )
        ]

    def __str__(self):
        return f"{self.name} ({self.code})"


class TeacherSubject(TenantModel):
    """Optional map of which teachers may teach which subjects."""

    teacher = models.ForeignKey(Teacher, on_delete=models.CASCADE, related_name="subject_links")
    subject = models.ForeignKey(Subject, on_delete=models.CASCADE, related_name="teacher_links")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "teacher", "subject"],
                name="unique_teacher_subject_per_school",
            )
        ]

    def check_same_school(self):
        _same(self.school_id, self.teacher, "The teacher")
        _same(self.school_id, self.subject, "The subject")

    def __str__(self):
        return f"{self.teacher} · {self.subject}"


class TimetableSlot(TenantModel):
    """One cell on a section timetable WorkItem (kind=timetable)."""

    work_item = models.ForeignKey(
        "workflow.WorkItem",
        on_delete=models.CASCADE,
        related_name="timetable_slots",
    )
    section = models.ForeignKey(Section, on_delete=models.PROTECT, related_name="timetable_slots")
    # Python weekday: 0=Monday … 6=Sunday. Assignable days follow school weekly offs.
    weekday = models.PositiveSmallIntegerField()
    period = models.ForeignKey(Period, on_delete=models.PROTECT, related_name="timetable_slots")
    subject = models.ForeignKey(Subject, on_delete=models.PROTECT, related_name="timetable_slots")
    teacher = models.ForeignKey(Teacher, on_delete=models.PROTECT, related_name="timetable_slots")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["work_item", "weekday", "period"],
                name="one_slot_per_period_weekday_on_item",
            )
        ]
        indexes = [
            models.Index(
                fields=["school", "teacher", "weekday", "period"],
                name="timetable_teacher_clash",
            ),
            models.Index(
                fields=["school", "section", "weekday", "period"],
                name="timetable_section_clash",
            ),
        ]

    def check_same_school(self):
        _same(self.school_id, self.work_item, "The timetable")
        _same(self.school_id, self.section, "The section")
        _same(self.school_id, self.period, "The period")
        _same(self.school_id, self.subject, "The subject")
        _same(self.school_id, self.teacher, "The teacher")

    def __str__(self):
        return f"{self.section} wd{self.weekday} p{self.period_id}"


class Substitution(TenantModel):
    """One teacher taking one lesson on one day, because its own teacher is on leave."""

    day = models.DateField()
    section = models.ForeignKey(Section, on_delete=models.PROTECT, related_name="substitutions")
    period = models.ForeignKey(Period, on_delete=models.PROTECT, related_name="substitutions")
    subject = models.ForeignKey(Subject, on_delete=models.PROTECT, related_name="substitutions")
    absent_teacher = models.ForeignKey(
        Teacher, on_delete=models.PROTECT, related_name="lessons_covered_by_others"
    )
    substitute = models.ForeignKey(Teacher, on_delete=models.PROTECT, related_name="cover_lessons")
    assigned_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="cover_assigned")
    assigned_at = models.DateTimeField(auto_now_add=True)
    # Kept, not deleted, so the school can see who was asked and when that changed.
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["day", "period__number", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["school", "day", "section", "period"],
                condition=models.Q(cancelled_at__isnull=True),
                name="one_substitute_per_lesson",
            ),
            models.UniqueConstraint(
                fields=["school", "day", "period", "substitute"],
                condition=models.Q(cancelled_at__isnull=True),
                name="substitute_one_class_at_a_time",
            ),
        ]

    def check_same_school(self):
        _same(self.school_id, self.section, "The section")
        _same(self.school_id, self.period, "The period")
        _same(self.school_id, self.subject, "The subject")
        _same(self.school_id, self.absent_teacher, "The absent teacher")
        _same(self.school_id, self.substitute, "The substitute")
        _same(self.school_id, self.assigned_by, "The person assigning")

    def __str__(self):
        return f"{self.day} {self.section} p{self.period_id}"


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


class CalendarEntry(TenantModel):
    """Holiday, exam, event, or special working day for one school."""

    class EntryType(models.TextChoices):
        HOLIDAY = "holiday", "Holiday"
        EXAM = "exam", "Exam"
        EVENT = "event", "Event"
        SPECIAL_WORKING = "special_working", "Special working day"

    name = models.CharField(max_length=120)
    entry_type = models.CharField(max_length=20, choices=EntryType.choices)
    start_date = models.DateField()
    end_date = models.DateField()

    class Meta:
        ordering = ["start_date", "pk"]
        indexes = [models.Index(fields=["school", "start_date", "end_date"])]

    def clean(self):
        super().clean()
        if self.end_date and self.start_date and self.end_date < self.start_date:
            raise ValidationError({"end_date": "End date cannot be before the start date."})
        if not (self.name or "").strip():
            raise ValidationError({"name": "Enter a name."})

    def save(self, *args, **kwargs):
        self.name = " ".join((self.name or "").split())
        if self.end_date is None and self.start_date is not None:
            self.end_date = self.start_date
        self.full_clean()
        super().save(*args, **kwargs)

    def covers(self, day):
        return self.start_date <= day <= self.end_date

    def __str__(self):
        return f"{self.name} ({self.get_entry_type_display()})"


class Exam(TenantModel):
    """One assessment in an academic year. Weight feeds the final weighted total."""

    academic_year = models.CharField(max_length=16)  # e.g. 2025-26
    name = models.CharField(max_length=120)
    term = models.CharField(max_length=32)  # e.g. 1, 2, final
    weight = models.DecimalField(max_digits=6, decimal_places=2, default=1)
    archived_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["academic_year", "term", "name", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["school", "academic_year", "name"],
                name="unique_exam_name_per_year",
            )
        ]

    def __str__(self):
        return f"{self.name} ({self.academic_year})"


class ExamSubject(TenantModel):
    """Max marks for a subject in one exam (school-wide for that exam)."""

    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name="exam_subjects")
    subject = models.ForeignKey(Subject, on_delete=models.PROTECT, related_name="exam_subjects")
    max_marks = models.DecimalField(max_digits=7, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "exam", "subject"],
                name="unique_exam_subject_per_school",
            )
        ]

    def check_same_school(self):
        _same(self.school_id, self.exam, "The exam")
        _same(self.school_id, self.subject, "The subject")

    def __str__(self):
        return f"{self.exam} · {self.subject} / {self.max_marks}"


class MarksSheet(TenantModel):
    """Header for a marks WorkItem: one exam + subject + section grid."""

    work_item = models.OneToOneField(
        "workflow.WorkItem",
        on_delete=models.CASCADE,
        related_name="marks_sheet",
    )
    exam = models.ForeignKey(Exam, on_delete=models.PROTECT, related_name="marks_sheets")
    subject = models.ForeignKey(Subject, on_delete=models.PROTECT, related_name="marks_sheets")
    section = models.ForeignKey(Section, on_delete=models.PROTECT, related_name="marks_sheets")

    class Meta:
        indexes = [
            models.Index(fields=["school", "exam", "subject", "section"], name="marks_sheet_lookup"),
        ]

    def check_same_school(self):
        _same(self.school_id, self.work_item, "The work item")
        _same(self.school_id, self.exam, "The exam")
        _same(self.school_id, self.subject, "The subject")
        _same(self.school_id, self.section, "The section")

    def __str__(self):
        return f"{self.section} · {self.exam} · {self.subject}"


class MarkEntry(TenantModel):
    """One student's marks on a marks WorkItem. Absent/exempt are not zero."""

    class Status(models.TextChoices):
        SCORED = "scored", "Scored"
        ABSENT = "absent", "Absent"
        EXEMPT = "exempt", "Exempt"

    work_item = models.ForeignKey(
        "workflow.WorkItem",
        on_delete=models.CASCADE,
        related_name="mark_entries",
    )
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="mark_entries")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.SCORED)
    marks = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "work_item", "student"],
                name="one_mark_entry_per_student_on_item",
            )
        ]

    def check_same_school(self):
        _same(self.school_id, self.work_item, "The marks sheet")
        _same(self.school_id, self.student, "The student")

    def __str__(self):
        if self.status == self.Status.SCORED:
            return f"{self.student} {self.marks}"
        return f"{self.student} {self.status}"


class GradeScale(TenantModel):
    """One active grade scale per school (bands + pass mark)."""

    name = models.CharField(max_length=80, default="Default")
    pass_mark = models.DecimalField(max_digits=5, decimal_places=2, default=33)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "name"],
                name="unique_grade_scale_name_per_school",
            )
        ]

    def __str__(self):
        return f"{self.name} (pass {self.pass_mark})"


class GradeBand(TenantModel):
    scale = models.ForeignKey(GradeScale, on_delete=models.CASCADE, related_name="bands")
    code = models.CharField(max_length=8)  # A1, B2, …
    label = models.CharField(max_length=40, blank=True)
    min_percent = models.DecimalField(max_digits=5, decimal_places=2)
    max_percent = models.DecimalField(max_digits=5, decimal_places=2)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["-min_percent", "sort_order", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["school", "scale", "code"],
                name="unique_grade_band_code_per_scale",
            )
        ]

    def check_same_school(self):
        _same(self.school_id, self.scale, "The grade scale")

    def __str__(self):
        return f"{self.code} {self.min_percent}-{self.max_percent}"


class ReportCard(TenantModel):
    """Versioned report card WorkItem for one student and term."""

    work_item = models.OneToOneField(
        "workflow.WorkItem",
        on_delete=models.CASCADE,
        related_name="report_card",
    )
    student = models.ForeignKey(Student, on_delete=models.PROTECT, related_name="report_cards")
    academic_year = models.CharField(max_length=16)
    term = models.CharField(max_length=32)
    # Snapshot filled from approved marks when approved/recomputed.
    snapshot = models.JSONField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["school", "student", "academic_year", "term"],
                name="report_card_lookup",
            )
        ]

    def check_same_school(self):
        _same(self.school_id, self.work_item, "The work item")
        _same(self.school_id, self.student, "The student")

    def __str__(self):
        return f"{self.student} · {self.term} {self.academic_year}"


class CoScholasticGrade(TenantModel):
    """Non-numeric grades (art, sports, behaviour) entered by the class teacher."""

    class Area(models.TextChoices):
        ART = "art", "Art"
        SPORTS = "sports", "Sports"
        BEHAVIOUR = "behaviour", "Behaviour"

    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="co_scholastic_grades")
    academic_year = models.CharField(max_length=16)
    term = models.CharField(max_length=32)
    area = models.CharField(max_length=20, choices=Area.choices)
    grade = models.CharField(max_length=8)  # A, B, C, …
    entered_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="co_scholastic_entered",
    )
    # Optional link when included on a report-card revision.
    report_card = models.ForeignKey(
        ReportCard,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="co_scholastic_grades",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "student", "academic_year", "term", "area"],
                name="unique_co_scholastic_per_student_term_area",
            )
        ]

    def check_same_school(self):
        _same(self.school_id, self.student, "The student")
        _same(self.school_id, self.entered_by, "The teacher")
        _same(self.school_id, self.report_card, "The report card")

    def __str__(self):
        return f"{self.student} {self.area} {self.grade}"


class ReleaseSchedule(TenantModel):
    """When report cards for a term become visible to parents."""

    academic_year = models.CharField(max_length=16)
    term = models.CharField(max_length=32)
    release_at = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)
    released_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="report_releases",
    )
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "academic_year", "term"],
                name="unique_release_schedule_per_term",
            )
        ]

    def check_same_school(self):
        _same(self.school_id, self.released_by, "The releaser")

    def __str__(self):
        return f"{self.term} {self.academic_year}"


class SchoolAuditEventQuerySet(AppendOnlyQuerySet):
    pass


class SchoolAuditEventManager(TenantManager):
    queryset_class = SchoolAuditEventQuerySet


class SchoolAuditEvent(AppendOnlyMixin, TenantModel):
    """School-scoped audit for calendar, settings, and people admin (not work items)."""

    class Action(models.TextChoices):
        CALENDAR_CREATE = "calendar_create", "Calendar entry added"
        CALENDAR_EDIT = "calendar_edit", "Calendar entry changed"
        CALENDAR_DELETE = "calendar_delete", "Calendar entry removed"
        SETTINGS_CHANGE = "settings_change", "Settings changed"
        REPORT_EXPORT = "report_export", "Attendance report exported"
        USER_CREATE = "user_create", "User created"
        USER_UPDATE = "user_update", "User updated"
        USER_RESET = "user_reset", "Password reset"
        USER_DEACTIVATE = "user_deactivate", "User deactivated"
        USER_REACTIVATE = "user_reactivate", "User reactivated"
        STUDENT_MOVE = "student_move", "Student moved section"
        BULK_IMPORT = "bulk_import", "Bulk import committed"
        ANNOUNCEMENT_CREATE = "announcement_create", "Announcement created"
        ANNOUNCEMENT_PUBLISH = "announcement_publish", "Announcement published"
        ANNOUNCEMENT_WITHDRAW = "announcement_withdraw", "Announcement withdrawn"
        LEAVE_SUBMIT = "leave_submit", "Leave submitted"
        LEAVE_APPROVE = "leave_approve", "Leave approved"
        LEAVE_REJECT = "leave_reject", "Leave rejected"
        LEAVE_CANCEL = "leave_cancel", "Leave cancelled"
        CONSENT_GRANT = "consent_grant", "Consent granted"
        CONSENT_WITHDRAW = "consent_withdraw", "Consent withdrawn"
        CONSENT_EXPORT = "consent_export", "Consent status exported"
        PRIVACY_PUBLISH = "privacy_publish", "Privacy notice published"
        DATA_EXPORT = "data_export", "School data export"
        CHILD_DELETE_HOLD = "child_delete_hold", "Child deletion hold"
        CHILD_DELETE_PURGE = "child_delete_purge", "Child data purged"
        SCHOOL_DELETE_HOLD = "school_delete_hold", "School deletion hold"
        SCHOOL_DELETE_PURGE = "school_delete_purge", "School data purged"
        COVER_ASSIGN = "cover_assign", "Substitute assigned"
        COVER_CANCEL = "cover_cancel", "Substitute cancelled"

    actor = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="school_audit_events",
    )
    action = models.CharField(max_length=32, choices=Action.choices)
    note = models.TextField(blank=True)
    old_value = models.JSONField(null=True, blank=True)
    new_value = models.JSONField(null=True, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    objects = SchoolAuditEventManager()
    unscoped = UnscopedManager.from_queryset(SchoolAuditEventQuerySet)()

    class Meta:
        ordering = ["-at", "-pk"]
        indexes = [models.Index(fields=["school", "at"])]

    def check_same_school(self):
        _same(self.school_id, self.actor, "The actor")

    def __str__(self):
        return f"{self.get_action_display()} at {self.at}"


class StudentSectionHistory(TenantModel):
    """Where a student sat before a move. Rows are kept; students are never hard-deleted."""

    student = models.ForeignKey(Student, on_delete=models.PROTECT, related_name="section_history")
    from_section = models.ForeignKey(
        Section,
        on_delete=models.PROTECT,
        related_name="moves_from",
    )
    to_section = models.ForeignKey(
        Section,
        on_delete=models.PROTECT,
        related_name="moves_to",
    )
    moved_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="student_moves",
    )
    note = models.CharField(max_length=200, blank=True)
    moved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-moved_at", "-pk"]
        indexes = [models.Index(fields=["school", "student", "moved_at"])]

    def check_same_school(self):
        _same(self.school_id, self.student, "The student")
        _same(self.school_id, self.from_section, "The previous section")
        _same(self.school_id, self.to_section, "The new section")
        _same(self.school_id, self.moved_by, "The person who moved them")

    def __str__(self):
        return f"{self.student_id}: {self.from_section_id} → {self.to_section_id}"


class BulkImportBatch(TenantModel):
    """One CSV upload: dry-run preview, then optional all-or-nothing commit."""

    class Kind(models.TextChoices):
        TEACHERS = "teachers", "Teachers"
        PARENTS = "parents", "Parents"
        STUDENTS = "students", "Students"
        LINKS = "links", "Parent–student links"

    class Status(models.TextChoices):
        PREVIEW = "preview", "Preview"
        COMMITTED = "committed", "Committed"
        CANCELLED = "cancelled", "Cancelled"
        EXPIRED = "expired", "Expired"

    class Mode(models.TextChoices):
        SKIP = "skip", "Skip existing"
        UPDATE = "update", "Update existing"

    kind = models.CharField(max_length=16, choices=Kind.choices)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PREVIEW)
    mode = models.CharField(max_length=16, choices=Mode.choices, default=Mode.SKIP)
    row_count = models.PositiveIntegerField(default=0)
    error_count = models.PositiveIntegerField(default=0)
    preview = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="bulk_imports",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ["-created_at", "-pk"]

    def check_same_school(self):
        _same(self.school_id, self.created_by, "The uploader")

    def __str__(self):
        return f"{self.kind} {self.status} ({self.row_count})"


class CredentialsSheet(TenantModel):
    """One-time download of temporary passwords after a successful bulk create."""

    batch = models.OneToOneField(
        BulkImportBatch,
        on_delete=models.CASCADE,
        related_name="credentials_sheet",
    )
    token = models.CharField(max_length=64, unique=True)
    # Signed JSON list of {username, full_name, role, password}. Never logged.
    payload = models.TextField()
    created_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="credentials_sheets",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    downloaded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def check_same_school(self):
        _same(self.school_id, self.batch, "The import batch")
        _same(self.school_id, self.created_by, "The creator")

    @property
    def is_available(self):
        if self.downloaded_at is not None:
            return False
        return timezone.now() < self.expires_at

    def __str__(self):
        return f"credentials for batch {self.batch_id}"


class Announcement(TenantModel):
    """School notice. Body is plain text only; escape on output."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"
        WITHDRAWN = "withdrawn", "Withdrawn"

    class Audience(models.TextChoices):
        SCHOOL = "school", "Whole school"
        SECTIONS = "sections", "Selected sections"

    title = models.CharField(max_length=200)
    body = models.TextField()
    audience = models.CharField(max_length=20, choices=Audience.choices, default=Audience.SCHOOL)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    publish_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    attachment_name = models.CharField(max_length=200, blank=True)
    attachment_path = models.CharField(max_length=500, blank=True)
    attachment_content_type = models.CharField(max_length=100, blank=True)
    attachment_size = models.PositiveIntegerField(null=True, blank=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="announcements_created",
    )
    withdrawn_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="announcements_withdrawn",
    )
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-publish_at", "-pk"]
        indexes = [
            models.Index(fields=["school", "status", "publish_at"]),
        ]

    def check_same_school(self):
        _same(self.school_id, self.created_by, "The author")
        if self.withdrawn_by_id:
            _same(self.school_id, self.withdrawn_by, "The withdrawer")

    @property
    def has_attachment(self):
        return bool(self.attachment_path)

    def is_visible_now(self, when=None):
        when = when or timezone.now()
        if self.status != self.Status.PUBLISHED:
            return False
        if self.publish_at and self.publish_at > when:
            return False
        if self.expires_at and self.expires_at <= when:
            return False
        return True

    def __str__(self):
        return self.title


class AnnouncementTarget(TenantModel):
    """Section target for an announcement (ignored when audience is school-wide)."""

    announcement = models.ForeignKey(
        Announcement,
        on_delete=models.CASCADE,
        related_name="targets",
    )
    section = models.ForeignKey(
        Section,
        on_delete=models.PROTECT,
        related_name="announcement_targets",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["announcement", "section"],
                name="one_target_per_announcement_section",
            ),
        ]

    def check_same_school(self):
        _same(self.school_id, self.announcement, "The announcement")
        _same(self.school_id, self.section, "The section")

    def __str__(self):
        return f"{self.announcement_id} → {self.section_id}"


class AnnouncementRead(TenantModel):
    """Per-user read marker for an announcement."""

    announcement = models.ForeignKey(
        Announcement,
        on_delete=models.CASCADE,
        related_name="reads",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="announcement_reads",
    )
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["announcement", "user"],
                name="one_read_per_announcement_user",
            ),
        ]
        indexes = [models.Index(fields=["school", "user", "read_at"])]

    def check_same_school(self):
        _same(self.school_id, self.announcement, "The announcement")
        _same(self.school_id, self.user, "The reader")

    def __str__(self):
        return f"read {self.announcement_id} by {self.user_id}"


class LeaveRequest(TenantModel):
    """Student (parent-filed) or teacher leave. Attendance is updated via revisions on approve."""

    class Kind(models.TextChoices):
        STUDENT = "student", "Student"
        TEACHER = "teacher", "Teacher"

    class Status(models.TextChoices):
        SUBMITTED = "submitted", "Submitted"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        CANCELLED = "cancelled", "Cancelled"

    kind = models.CharField(max_length=20, choices=Kind.choices)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SUBMITTED)
    student = models.ForeignKey(
        Student,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="leave_requests",
    )
    teacher = models.ForeignKey(
        Teacher,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="leave_requests",
    )
    from_date = models.DateField()
    to_date = models.DateField()
    reason = models.TextField()
    submitted_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="leave_requests_submitted",
    )
    decided_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="leave_requests_decided",
    )
    decision_reason = models.TextField(blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    # { "YYYY-MM-DD": "previous_mark_status" } for reversing attendance after approval.
    applied_days = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["school", "status", "from_date"]),
            models.Index(fields=["school", "student", "status"]),
            models.Index(fields=["school", "teacher", "status"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(kind="student", student__isnull=False, teacher__isnull=True)
                    | models.Q(kind="teacher", teacher__isnull=False, student__isnull=True)
                ),
                name="leave_subject_matches_kind",
            ),
            models.CheckConstraint(
                condition=models.Q(to_date__gte=models.F("from_date")),
                name="leave_to_date_gte_from_date",
            ),
        ]

    def check_same_school(self):
        _same(self.school_id, self.submitted_by, "The submitter")
        if self.student_id:
            _same(self.school_id, self.student, "The student")
        if self.teacher_id:
            _same(self.school_id, self.teacher, "The teacher")
        if self.decided_by_id:
            _same(self.school_id, self.decided_by, "The decider")

    def __str__(self):
        who = self.student or self.teacher
        return f"Leave {self.from_date}–{self.to_date} ({who})"


class Notification(TenantModel):
    """In-app notification row. Deliveries (email etc.) hang off this."""

    class EventType(models.TextChoices):
        ABSENCE_MARKED = "absence_marked", "Absence marked"
        LEAVE_DECIDED = "leave_decided", "Leave decided"
        ANNOUNCEMENT_NEW = "announcement_new", "New announcement"
        REPORT_CARD_RELEASED = "report_card_released", "Report card released"
        ATTENDANCE_REMINDER = "attendance_reminder", "Attendance reminder"
        PASSWORD_RESET_ADMIN = "password_reset_admin", "Password reset (admin notice)"
        COVER_LESSON = "cover_lesson", "Cover lesson"
        PASSWORD_RESET_LINK = "password_reset_link", "Password reset link"

    recipient = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    event_type = models.CharField(max_length=40, choices=EventType.choices)
    title = models.CharField(max_length=200)
    body = models.TextField()
    link = models.CharField(max_length=500, blank=True)
    # Opaque idempotency token shared by all channel deliveries for this event+recipient.
    idempotency_key = models.CharField(max_length=191)
    source_type = models.CharField(max_length=100, blank=True)
    source_id = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["school", "recipient", "read_at", "created_at"]),
            models.Index(fields=["school", "event_type", "created_at"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["school", "recipient", "idempotency_key"],
                name="one_notification_per_recipient_key",
            ),
        ]

    def check_same_school(self):
        _same(self.school_id, self.recipient, "The recipient")

    def __str__(self):
        return f"{self.event_type} → {self.recipient_id}"


class NotificationDelivery(TenantModel):
    """Outbox row: worker claims pending deliveries and sends on a channel."""

    class Channel(models.TextChoices):
        IN_APP = "in_app", "In-app"
        EMAIL = "email", "Email"
        # Optional; never in DEFAULT_CHANNELS. Requires WhatsApp consent (see privacy.parent_allows_purpose).
        WHATSAPP = "whatsapp", "WhatsApp"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    notification = models.ForeignKey(
        Notification,
        on_delete=models.CASCADE,
        related_name="deliveries",
    )
    channel = models.CharField(max_length=20, choices=Channel.choices)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=200, blank=True)
    provider_message_id = models.CharField(max_length=120, blank=True)
    # Channel-scoped idempotency (same as notification key + channel).
    idempotency_key = models.CharField(max_length=220)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["next_attempt_at", "pk"]
        indexes = [
            models.Index(fields=["status", "next_attempt_at", "id"]),
            models.Index(fields=["school", "status", "channel"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["school", "idempotency_key"],
                name="one_delivery_per_school_idempotency_key",
            ),
            models.UniqueConstraint(
                fields=["notification", "channel"],
                name="one_delivery_per_notification_channel",
            ),
        ]

    def check_same_school(self):
        _same(self.school_id, self.notification, "The notification")

    def __str__(self):
        return f"{self.channel}:{self.status}:{self.notification_id}"


class NotificationPreference(TenantModel):
    """Per-user channel toggle for an event type. Missing row = use defaults."""

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="notification_preferences",
    )
    event_type = models.CharField(max_length=40, choices=Notification.EventType.choices)
    channel = models.CharField(max_length=20, choices=NotificationDelivery.Channel.choices)
    enabled = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "user", "event_type", "channel"],
                name="one_pref_per_user_event_channel",
            ),
        ]

    def check_same_school(self):
        _same(self.school_id, self.user, "The user")

    def __str__(self):
        return f"{self.user_id}:{self.event_type}:{self.channel}={'on' if self.enabled else 'off'}"


class NotificationEmailCapCounter(TenantModel):
    """Shared daily email caps (school-wide and per-user). Database-backed so workers share counts."""

    day = models.DateField()
    # "school" or "user:<id>" — one row per school/day/scope.
    scope = models.CharField(max_length=64)
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "day", "scope"],
                name="one_email_cap_counter_per_school_day_scope",
            ),
        ]

    def __str__(self):
        return f"{self.school_id}:{self.day}:{self.scope}={self.count}"


class AiUsage(TenantModel):
    """AI questions and tokens used in one month. Counts only: never what was asked."""

    month = models.DateField()  # first day of the month
    questions = models.PositiveIntegerField(default=0)
    input_tokens = models.PositiveBigIntegerField(default=0)
    output_tokens = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["school", "month"], name="one_ai_usage_row_per_month"),
        ]

    def __str__(self):
        return f"{self.school_id}:{self.month:%Y-%m}={self.questions}"


class NotifyOpsCounter(models.Model):
    """Cross-tenant ops counters (hook failures, etc.). Not school-scoped."""

    name = models.CharField(max_length=64, unique=True)
    value = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.name}={self.value}"


# --- Phase 9b: privacy notices, consent, data-rights holds ----------------------


class PlatformPrivacyNoticeDraft(models.Model):
    """Platform-owned default privacy notice text (DRAFT until a lawyer reviews)."""

    version = models.CharField(max_length=32, unique=True)
    language = models.CharField(max_length=16, default="en")
    title = models.CharField(max_length=200)
    body = models.TextField()
    is_current = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="privacy_drafts_edited",
    )

    class Meta:
        ordering = ["-updated_at", "-pk"]

    def __str__(self):
        return f"draft {self.version} ({self.language})"


class PrivacyNotice(TenantModel):
    """Versioned privacy notice for one school (copied from platform draft or edited)."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"
        ARCHIVED = "archived", "Archived"

    version = models.CharField(max_length=32)
    language = models.CharField(max_length=16, default="en")
    title = models.CharField(max_length=200)
    body = models.TextField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    effective_on = models.DateField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-effective_on", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["school", "version", "language"],
                name="one_privacy_notice_per_school_version_lang",
            ),
        ]
        indexes = [models.Index(fields=["school", "status", "effective_on"])]

    def __str__(self):
        return f"{self.school_id}:{self.version}/{self.language}"


class ConsentPurpose(models.TextChoices):
    """Purposes shown on the consent screen. Core is required; others optional."""

    CORE_SCHOOL_SERVICE = "core_school_service", "Core school service"
    WHATSAPP_UPDATES = "whatsapp_updates", "WhatsApp updates (optional)"
    AI_FEATURES = "ai_features", "AI features (optional)"


REQUIRED_CONSENT_PURPOSES = frozenset({ConsentPurpose.CORE_SCHOOL_SERVICE})


class ConsentRecordQuerySet(AppendOnlyQuerySet):
    pass


class ConsentRecordManager(TenantManager):
    queryset_class = ConsentRecordQuerySet


class ConsentRecord(AppendOnlyMixin, TenantModel):
    """Append-only consent given by a parent/guardian for a child and notice version."""

    class Decision(models.TextChoices):
        GRANTED = "granted", "Granted"
        WITHDRAWN = "withdrawn", "Withdrawn"

    class HowGiven(models.TextChoices):
        IN_APP = "in_app", "In-app tick"

    parent = models.ForeignKey(User, on_delete=models.PROTECT, related_name="consent_records")
    student = models.ForeignKey(Student, on_delete=models.PROTECT, related_name="consent_records")
    notice = models.ForeignKey(PrivacyNotice, on_delete=models.PROTECT, related_name="consent_records")
    purpose = models.CharField(max_length=40, choices=ConsentPurpose.choices)
    decision = models.CharField(max_length=16, choices=Decision.choices)
    how_given = models.CharField(max_length=16, choices=HowGiven.choices, default=HowGiven.IN_APP)
    # Masked IP (last octet / last hextet zeroed) — never store full client IP here.
    source_ip_masked = models.CharField(max_length=64, blank=True)
    # Explicit: consent is by the parent/guardian, not the child.
    given_by_parent_guardian = models.BooleanField(default=True)
    at = models.DateTimeField(auto_now_add=True)

    objects = ConsentRecordManager()
    unscoped = UnscopedManager.from_queryset(ConsentRecordQuerySet)()

    class Meta:
        ordering = ["-at", "-pk"]
        indexes = [
            models.Index(fields=["school", "parent", "student", "purpose", "at"]),
            models.Index(fields=["school", "notice", "purpose"]),
        ]

    def check_same_school(self):
        _same(self.school_id, self.parent, "The parent")
        _same(self.school_id, self.student, "The student")
        _same(self.school_id, self.notice, "The notice")

    def __str__(self):
        return f"{self.purpose}:{self.decision} child={self.student_id}"


class DataExportJob(TenantModel):
    """One-time school data export for a written school-admin request (tech team)."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        READY = "ready", "Ready"
        EXPIRED = "expired", "Expired"
        FAILED = "failed", "Failed"

    requested_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="data_export_jobs",
    )
    request_reference = models.CharField(max_length=200)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    token = models.CharField(max_length=64, unique=True)
    file_path = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    downloaded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["school", "created_at"])]

    def check_same_school(self):
        _same(self.school_id, self.requested_by, "The requester")


class ChildDeletionHold(TenantModel):
    """Soft-delete hold for a child's personal data (30 days, then purge)."""

    class Status(models.TextChoices):
        HOLD = "hold", "On hold"
        PURGED = "purged", "Purged"
        CANCELLED = "cancelled", "Cancelled"

    student = models.ForeignKey(Student, on_delete=models.PROTECT, related_name="deletion_holds")
    requested_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="child_deletion_holds",
    )
    request_reference = models.CharField(max_length=200)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.HOLD)
    dispute_open = models.BooleanField(default=False)
    hold_until = models.DateTimeField()
    purged_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def check_same_school(self):
        _same(self.school_id, self.student, "The student")
        _same(self.school_id, self.requested_by, "The requester")


class SchoolDeletionHold(TenantModel):
    """Contract-end school data deletion hold + signed-off checklist."""

    class Status(models.TextChoices):
        HOLD = "hold", "On hold"
        PURGED = "purged", "Purged"
        CANCELLED = "cancelled", "Cancelled"

    requested_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="school_deletion_holds",
    )
    request_reference = models.CharField(max_length=200)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.HOLD)
    hold_until = models.DateTimeField()
    checklist = models.JSONField(default=dict, blank=True)
    signed_off_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="school_deletion_signoffs",
    )
    signed_off_at = models.DateTimeField(null=True, blank=True)
    purged_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def check_same_school(self):
        _same(self.school_id, self.requested_by, "The requester")
        _same(self.school_id, self.signed_off_by, "The sign-off")
