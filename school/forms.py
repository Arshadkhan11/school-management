import re

from django import forms
from django.contrib.auth import password_validation
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError
from django.core.exceptions import ValidationError as DjangoValidationError

from .calendar import WEEKDAY_LABELS
from .models import CalendarEntry, Section, Student, Subject, Teacher, User


def clean_phone(value, required=False):
    value = (value or "").strip()
    if not value:
        if required:
            raise ValidationError("Enter a phone number.")
        return ""
    digits = re.sub(r"\D", "", value)
    if len(digits) < 10 or len(digits) > 13:
        raise ValidationError("Enter a phone number with at least 10 digits.")
    return value


def _field_id(form, name):
    if form.auto_id:
        return form.auto_id % name
    return f"id_{name}"


def apply_widget_state(form):
    errors = form._errors or {}
    for name, field in form.fields.items():
        widget = field.widget
        field_errors = errors.get(name)
        field_id = _field_id(form, name)
        if isinstance(widget, (forms.CheckboxSelectMultiple, forms.CheckboxInput, forms.HiddenInput)):
            if field_errors:
                widget.attrs["aria-invalid"] = "true"
                widget.attrs["aria-describedby"] = f"{field_id}_error"
            continue
        classes = ["field-input"]
        described = []
        if field.help_text:
            described.append(f"{field_id}_help")
        if field_errors:
            classes.append("field-input-error")
            widget.attrs["aria-invalid"] = "true"
            described.append(f"{field_id}_error")
        else:
            widget.attrs.pop("aria-invalid", None)
        if described:
            widget.attrs["aria-describedby"] = " ".join(described)
        else:
            widget.attrs.pop("aria-describedby", None)
        widget.attrs["class"] = " ".join(classes)


class WidgetStyleMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        apply_widget_state(self)

    def full_clean(self):
        super().full_clean()
        apply_widget_state(self)


class StyledForm(WidgetStyleMixin, forms.Form):
    pass


class StyledModelForm(WidgetStyleMixin, forms.ModelForm):
    pass


class SignInForm(WidgetStyleMixin, AuthenticationForm):
    error_messages = {
        **AuthenticationForm.error_messages,
        "invalid_login": "That username or password is not right. Try again.",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        username = self.fields["username"]
        password = self.fields["password"]
        username.label = "Username"
        username.widget = forms.TextInput()
        username.widget.attrs["autofocus"] = True
        username.widget.attrs["autocomplete"] = "username"
        username.widget.attrs["autocapitalize"] = "none"
        username.widget.attrs["spellcheck"] = "false"
        username.error_messages["required"] = "Enter your username."
        password.widget.attrs["autocomplete"] = "current-password"
        password.error_messages["required"] = "Enter your password."
        apply_widget_state(self)

    def clean(self):
        username = self.cleaned_data.get("username")
        password = self.cleaned_data.get("password")
        if username and password:
            from django.contrib.auth import authenticate

            self.user_cache = authenticate(self.request, username=username, password=password)
            if self.user_cache is None:
                raise ValidationError(self.error_messages["invalid_login"], code="invalid_login")
            self.confirm_login_allowed(self.user_cache)
        return self.cleaned_data


class StudentForm(StyledModelForm):
    # The tenant manager raises with no school, so the class itself cannot touch it.
    section = forms.ModelChoiceField(queryset=Section.unscoped.none(), label="Section")

    class Meta:
        model = Student
        fields = [
            "full_name",
            "admission_number",
            "section",
            "roll_number",
            "guardian_name",
            "guardian_phone",
        ]
        labels = {
            "full_name": "Full name",
            "admission_number": "Admission number",
            "section": "Section",
            "roll_number": "Roll number",
            "guardian_name": "Parent or guardian",
            "guardian_phone": "Parent phone",
        }
        help_texts = {
            "admission_number": "The number already printed on the admission form.",
            "roll_number": "Used only inside this section.",
            "guardian_name": "Optional.",
            "guardian_phone": "Optional.",
        }
        widgets = {
            "full_name": forms.TextInput(attrs={"autocomplete": "name"}),
            "admission_number": forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}),
            "roll_number": forms.TextInput(attrs={"autocomplete": "off"}),
            "guardian_name": forms.TextInput(attrs={"autocomplete": "name"}),
            "guardian_phone": forms.TextInput(attrs={"autocomplete": "tel", "inputmode": "tel"}),
        }

    def __init__(self, *args, school, **kwargs):
        self.school = school
        super().__init__(*args, **kwargs)
        self.fields["section"].queryset = Section.objects.filter(school=school, archived_at__isnull=True)
        self.fields["section"].empty_label = "Choose a section"
        self.fields["section"].label_from_instance = lambda section: section.label
        self.fields["full_name"].error_messages["required"] = "Enter the student's full name."
        self.fields["admission_number"].error_messages["required"] = "Enter the admission number."
        self.fields["section"].error_messages["required"] = "Choose a section."
        self.fields["roll_number"].error_messages["required"] = "Enter the roll number."
        apply_widget_state(self)

    def clean_full_name(self):
        name = " ".join(self.cleaned_data["full_name"].split())
        if len(name) < 2:
            raise ValidationError("Enter the student's full name.")
        return name

    def clean_admission_number(self):
        value = self.cleaned_data["admission_number"].strip()
        if not value:
            raise ValidationError("Enter the admission number.")
        taken = Student.objects.filter(school=self.school, admission_number__iexact=value)
        if self.instance.pk:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise ValidationError("This admission number is already used.")
        return value

    def clean_roll_number(self):
        value = self.cleaned_data["roll_number"].strip()
        if not value:
            raise ValidationError("Enter the roll number.")
        return value

    def clean_guardian_name(self):
        return " ".join((self.cleaned_data.get("guardian_name") or "").split())

    def clean_guardian_phone(self):
        return clean_phone(self.cleaned_data.get("guardian_phone", ""))

    def clean(self):
        cleaned = super().clean()
        section = cleaned.get("section")
        roll = cleaned.get("roll_number")
        if section and section.school_id != self.school.id:
            self.add_error("section", "Choose a section from this school.")
        if section and roll:
            taken = Student.objects.filter(section=section, roll_number__iexact=roll)
            if self.instance.pk:
                taken = taken.exclude(pk=self.instance.pk)
            if taken.exists():
                self.add_error("roll_number", "This roll number is already used in that section.")
        return cleaned

    def save(self, commit=True):
        student = super().save(commit=False)
        student.school = self.school
        if commit:
            student.save()
        return student


class SectionForm(StyledModelForm):
    class_teacher = forms.ModelChoiceField(
        queryset=Teacher.unscoped.none(),
        required=False,
        label="Class teacher",
    )

    class Meta:
        model = Section
        fields = ["grade", "name", "class_teacher"]
        labels = {
            "grade": "Class",
            "name": "Section",
            "class_teacher": "Class teacher",
        }
        help_texts = {
            "grade": "For example, 6 or LKG.",
            "name": "For example, A.",
        }

    def __init__(self, *args, school, **kwargs):
        self.school = school
        super().__init__(*args, **kwargs)
        self.fields["class_teacher"].queryset = (
            Teacher.objects.filter(school=school, archived_at__isnull=True)
            .select_related("user")
            .order_by("user__full_name")
        )
        self.fields["class_teacher"].required = False
        self.fields["class_teacher"].empty_label = "No class teacher yet"
        self.fields["class_teacher"].label_from_instance = lambda teacher: teacher.user.full_name
        self.fields["grade"].error_messages["required"] = "Enter the class."
        self.fields["name"].error_messages["required"] = "Enter the section."
        apply_widget_state(self)

    def clean_grade(self):
        grade = self.cleaned_data["grade"].strip()
        if not grade:
            raise ValidationError("Enter the class.")
        return grade

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if not name:
            raise ValidationError("Enter the section.")
        return name

    def clean(self):
        cleaned = super().clean()
        grade = cleaned.get("grade")
        name = cleaned.get("name")
        teacher = cleaned.get("class_teacher")
        if grade and name:
            taken = Section.objects.filter(school=self.school, grade__iexact=grade, name__iexact=name)
            if self.instance.pk:
                taken = taken.exclude(pk=self.instance.pk)
            if taken.exists():
                self.add_error("name", "This section is already on the list.")
        if teacher and teacher.school_id != self.school.id:
            self.add_error("class_teacher", "Choose a teacher from this school.")
        return cleaned

    def save(self, commit=True):
        section = super().save(commit=False)
        section.school = self.school
        if commit:
            section.save()
        return section


def _password_errors(user, password):
    try:
        password_validation.validate_password(password, user=user)
    except DjangoValidationError as exc:
        return exc.messages
    return []


class TeacherForm(StyledForm):
    full_name = forms.CharField(label="Full name", max_length=120)
    employee_code = forms.CharField(
        label="Employee code",
        max_length=32,
        help_text="A short code your office uses, such as T-101.",
    )
    email = forms.EmailField(label="Email")
    phone = forms.CharField(label="Phone", required=False, help_text="Optional.")
    password = forms.CharField(
        label="Password",
        required=False,
        widget=forms.PasswordInput,
        help_text="At least 8 characters.",
    )
    password_confirm = forms.CharField(
        label="Password again",
        required=False,
        widget=forms.PasswordInput,
    )
    sections = forms.ModelMultipleChoiceField(
        label="Class teacher for",
        queryset=Section.unscoped.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "choice-list"}),
        help_text="Optional. Tick a section to make this teacher its class teacher. Saving moves that role if someone else has it.",
    )

    field_order = [
        "full_name",
        "employee_code",
        "email",
        "phone",
        "password",
        "password_confirm",
        "sections",
    ]

    def __init__(self, *args, school, instance=None, **kwargs):
        self.school = school
        self.instance = instance
        self.temporary_password = None
        super().__init__(*args, **kwargs)
        self.fields["sections"].queryset = Section.objects.filter(
            school=school, archived_at__isnull=True
        ).select_related("class_teacher__user")
        self.fields["sections"].label_from_instance = self._section_label
        self.fields["full_name"].widget.attrs["autocomplete"] = "name"
        self.fields["email"].widget.attrs.update({"autocomplete": "off", "inputmode": "email"})
        self.fields["phone"].widget.attrs.update({"autocomplete": "tel", "inputmode": "tel"})
        self.fields["employee_code"].widget.attrs["spellcheck"] = "false"
        self.fields["full_name"].error_messages["required"] = "Enter the teacher's full name."
        self.fields["employee_code"].error_messages["required"] = "Enter the employee code."
        self.fields["email"].error_messages["required"] = "Enter an email address."
        if self.instance is None:
            # Username and temporary password are generated on save and shown once.
            self.fields.pop("password")
            self.fields.pop("password_confirm")
        else:
            self.fields["full_name"].initial = self.instance.user.full_name
            self.fields["email"].initial = self.instance.user.email
            self.fields["employee_code"].initial = self.instance.employee_code
            self.fields["phone"].initial = self.instance.phone
            self.fields["sections"].initial = list(self.instance.class_sections.all())
            self.fields["password"].help_text = "Leave blank to keep the current password."
            self.fields["password_confirm"].help_text = "Leave blank to keep the current password."
        apply_widget_state(self)

    def _section_label(self, section):
        teacher = section.class_teacher
        if teacher and (self.instance is None or teacher.pk != self.instance.pk):
            return f"{section.label} (currently {teacher.user.full_name})"
        return section.label

    def clean_full_name(self):
        name = " ".join(self.cleaned_data["full_name"].split())
        if len(name) < 2:
            raise ValidationError("Enter the teacher's full name.")
        return name

    def clean_employee_code(self):
        code = self.cleaned_data["employee_code"].strip()
        if not code:
            raise ValidationError("Enter the employee code.")
        taken = Teacher.objects.filter(school=self.school, employee_code__iexact=code)
        if self.instance is not None:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise ValidationError("This employee code is already used.")
        return code

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        # Unique within this school only — never probe other schools' logins.
        taken = User.objects.filter(school=self.school, email__iexact=email)
        if self.instance is not None:
            taken = taken.exclude(pk=self.instance.user_id)
        if taken.exists():
            raise ValidationError("This email already has a login.")
        return email

    def clean_phone(self):
        return clean_phone(self.cleaned_data.get("phone", ""))

    def clean(self):
        cleaned = super().clean()
        if self.instance is None:
            return cleaned
        password = cleaned.get("password") or ""
        confirm = cleaned.get("password_confirm") or ""
        if password or confirm:
            if not password:
                self.add_error("password", "Enter a password.")
            elif password != confirm:
                self.add_error("password_confirm", "Those passwords do not match.")
            else:
                for message in _password_errors(self.instance.user, password):
                    self.add_error("password", message)
        return cleaned

    def save(self):
        from .accounts import apply_temporary_password, generate_username

        data = self.cleaned_data
        password = data.get("password") or ""
        if self.instance is None:
            user = User(
                school=self.school,
                username=generate_username(self.school, User.Role.TEACHER),
                email=data["email"],
                full_name=data["full_name"],
                role=User.Role.TEACHER,
            )
            self.temporary_password = apply_temporary_password(user)
            user.save()
            teacher = Teacher.objects.create(
                user=user,
                school=self.school,
                employee_code=data["employee_code"],
                phone=data.get("phone") or "",
            )
        else:
            teacher = self.instance
            user = teacher.user
            user.full_name = data["full_name"]
            user.email = data["email"]
            if password:
                user.set_password(password)
            user.save()
            teacher.employee_code = data["employee_code"]
            teacher.phone = data.get("phone") or ""
            teacher.save()
        self._assign_sections(teacher, data["sections"])
        return teacher

    def _assign_sections(self, teacher, selected):
        selected_ids = {section.pk for section in selected}
        for section in teacher.class_sections.exclude(pk__in=selected_ids):
            section.class_teacher = None
            section.save(update_fields=["class_teacher"])
        for section in selected:
            if section.class_teacher_id != teacher.pk:
                section.class_teacher = teacher
                section.save(update_fields=["class_teacher"])


class ParentForm(StyledForm):
    full_name = forms.CharField(label="Full name", max_length=120)
    email = forms.EmailField(label="Email")
    password = forms.CharField(
        label="Password",
        required=False,
        widget=forms.PasswordInput,
        help_text="At least 8 characters.",
    )
    password_confirm = forms.CharField(
        label="Password again",
        required=False,
        widget=forms.PasswordInput,
    )
    students = forms.ModelMultipleChoiceField(
        label="Children",
        queryset=Student.unscoped.none(),
        widget=forms.CheckboxSelectMultiple(attrs={"class": "choice-list"}),
        help_text="Tick each child this parent should see.",
        error_messages={"required": "Choose at least one child."},
    )

    def __init__(self, *args, school, instance=None, **kwargs):
        self.school = school
        self.instance = instance
        self.temporary_password = None
        super().__init__(*args, **kwargs)
        self.fields["students"].queryset = Student.objects.filter(
            school=school, archived_at__isnull=True
        ).select_related("section")
        self.fields["students"].label_from_instance = (
            lambda student: f"{student.full_name} · {student.section.label}"
        )
        self.fields["full_name"].error_messages["required"] = "Enter the parent's name."
        self.fields["email"].error_messages["required"] = "Enter an email address."
        self.fields["full_name"].widget.attrs["autocomplete"] = "name"
        self.fields["email"].widget.attrs.update({"autocomplete": "off", "inputmode": "email"})
        if self.instance is None:
            self.fields.pop("password")
            self.fields.pop("password_confirm")
        else:
            self.fields["full_name"].initial = self.instance.full_name
            self.fields["email"].initial = self.instance.email
            self.fields["students"].initial = Student.objects.filter(parent_links__parent=self.instance)
            self.fields["password"].help_text = "Leave blank to keep the current password."
            self.fields["password_confirm"].help_text = "Leave blank to keep the current password."
        apply_widget_state(self)

    def clean_full_name(self):
        name = " ".join(self.cleaned_data["full_name"].split())
        if len(name) < 2:
            raise ValidationError("Enter the parent's name.")
        return name

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        taken = User.objects.filter(school=self.school, email__iexact=email)
        if self.instance is not None:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise ValidationError("This email already has a login.")
        return email

    def clean(self):
        cleaned = super().clean()
        if self.instance is not None:
            password = cleaned.get("password") or ""
            confirm = cleaned.get("password_confirm") or ""
            if password or confirm:
                if not password:
                    self.add_error("password", "Enter a password.")
                elif password != confirm:
                    self.add_error("password_confirm", "Those passwords do not match.")
                else:
                    for message in _password_errors(self.instance, password):
                        self.add_error("password", message)
        students = cleaned.get("students")
        if students is not None:
            for student in students:
                if student.school_id != self.school.id:
                    self.add_error("students", "Choose children from this school.")
                    break
        return cleaned

    def save(self):
        from .accounts import apply_temporary_password, generate_username
        from .models import ParentLink

        data = self.cleaned_data
        password = data.get("password") or ""
        if self.instance is None:
            user = User(
                school=self.school,
                username=generate_username(self.school, User.Role.PARENT),
                email=data["email"],
                full_name=data["full_name"],
                role=User.Role.PARENT,
            )
            self.temporary_password = apply_temporary_password(user)
            user.save()
        else:
            user = self.instance
            user.full_name = data["full_name"]
            user.email = data["email"]
            if password:
                user.set_password(password)
            user.save()
        selected = list(data["students"])
        selected_ids = [student.pk for student in selected]
        ParentLink.objects.filter(parent=user).exclude(student_id__in=selected_ids).delete()
        existing = set(
            ParentLink.objects.filter(parent=user).values_list("student_id", flat=True)
        )
        for student in selected:
            if student.pk not in existing:
                ParentLink.objects.create(school=self.school, parent=user, student=student)
        return user


class SettingsForm(StyledForm):
    full_name = forms.CharField(label="Your name", max_length=120)
    school_name = forms.CharField(label="School name", max_length=120, required=False)
    password = forms.CharField(
        label="New password",
        required=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text="Optional. Leave blank to keep the current password.",
    )
    password_confirm = forms.CharField(
        label="New password again",
        required=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text="Optional.",
    )

    def __init__(self, *args, include_school, user, **kwargs):
        self.include_school = include_school
        self.user = user
        super().__init__(*args, **kwargs)
        self.fields["full_name"].error_messages["required"] = "Enter your name."
        self.fields["full_name"].widget.attrs["autocomplete"] = "name"
        if not include_school:
            del self.fields["school_name"]
        else:
            self.fields["school_name"].required = True
            self.fields["school_name"].error_messages["required"] = "Enter the school name."
            self.fields["school_name"].help_text = "This is the name in the top bar."
        apply_widget_state(self)

    def clean_full_name(self):
        name = " ".join(self.cleaned_data["full_name"].split())
        if len(name) < 2:
            raise ValidationError("Enter your name.")
        return name

    def clean_school_name(self):
        if not self.include_school:
            return ""
        name = " ".join(self.cleaned_data.get("school_name", "").split())
        if len(name) < 2:
            raise ValidationError("Enter the school name.")
        return name

    def clean(self):
        cleaned = super().clean()
        password = cleaned.get("password") or ""
        confirm = cleaned.get("password_confirm") or ""
        if password or confirm:
            if not password:
                self.add_error("password", "Enter a password.")
            elif password != confirm:
                self.add_error("password_confirm", "Those passwords do not match.")
            else:
                for message in _password_errors(self.user, password):
                    self.add_error("password", message)
        return cleaned


class StyleSampleForm(StyledForm):
    full_name = forms.CharField(
        label="Student name",
        error_messages={"required": "Enter the student's full name."},
    )
    section = forms.ChoiceField(
        label="Section",
        choices=(
            ("", "Choose a section"),
            ("6A", "Class 6 A"),
            ("6B", "Class 6 B"),
        ),
        error_messages={"required": "Choose a section."},
    )
    note = forms.CharField(
        label="Note",
        required=False,
        help_text="Optional. This sample form does not save anything.",
    )

    def clean_full_name(self):
        name = " ".join(self.cleaned_data.get("full_name", "").split())
        if len(name) < 2:
            raise ValidationError("Enter the student's full name.")
        return name

    def clean_section(self):
        value = self.cleaned_data.get("section")
        if not value:
            raise ValidationError("Choose a section.")
        return value


class WeeklyOffsForm(StyledForm):
    weekly_offs = forms.MultipleChoiceField(
        label="Weekly days off",
        choices=[(str(i), WEEKDAY_LABELS[i]) for i in range(7)],
        widget=forms.CheckboxSelectMultiple,
        required=False,
        help_text="Days with no school every week. Default is Sunday.",
    )

    def clean_weekly_offs(self):
        values = self.cleaned_data.get("weekly_offs") or []
        return [int(v) for v in values]


class CalendarEntryForm(StyledForm):
    name = forms.CharField(
        label="Name",
        max_length=120,
        error_messages={"required": "Enter a name."},
    )
    entry_type = forms.ChoiceField(
        label="Type",
        choices=CalendarEntry.EntryType.choices,
        error_messages={"required": "Choose a type."},
    )
    start_date = forms.DateField(
        label="Start date",
        error_messages={"required": "Enter the start date.", "invalid": "Enter a date like 2026-01-26."},
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    end_date = forms.DateField(
        label="End date",
        required=False,
        help_text="Leave blank for a single day.",
        error_messages={"invalid": "Enter a date like 2026-01-26."},
        widget=forms.DateInput(attrs={"type": "date"}),
    )

    def clean_name(self):
        name = " ".join((self.cleaned_data.get("name") or "").split())
        if len(name) < 2:
            raise ValidationError("Enter a name.")
        return name

    def clean(self):
        cleaned = super().clean()
        start = cleaned.get("start_date")
        end = cleaned.get("end_date") or start
        cleaned["end_date"] = end
        if start and end and end < start:
            self.add_error("end_date", "End date cannot be before the start date.")
        return cleaned


class BulkCalendarForm(StyledForm):
    dates = forms.CharField(
        label="Dates",
        widget=forms.Textarea(attrs={"rows": 6}),
        help_text="One per line: 2026-01-26 or 2026-01-26,Republic Day or 2026-10-20,2026-10-22,Diwali,holiday",
        error_messages={"required": "Paste at least one date."},
    )


class SchoolAttendanceSettingsForm(StyledForm):
    attendance_edit_cutoff = forms.TimeField(
        label="Attendance edit cutoff",
        help_text="Teachers can edit a submitted register until this time on the same day.",
        widget=forms.TimeInput(attrs={"type": "time"}),
    )
    late_arrival_until = forms.TimeField(
        label="Late arrival until",
        help_text="Class teachers may change Absent to Late until this time, without a full correction.",
        widget=forms.TimeInput(attrs={"type": "time"}),
    )
    approval_mode = forms.ChoiceField(
        label="Correction approval",
        choices=[
            ("strict", "Strict — every correction needs a second approver"),
            ("relaxed", "Relaxed — coordinators and admins may correct directly"),
        ],
        help_text="Teacher requests always need approval. Only the school admin can change this.",
    )


class LateArrivalForm(StyledForm):
    student = forms.ChoiceField(
        label="Student",
        error_messages={"required": "Choose the student who arrived late."},
    )
    note = forms.CharField(
        label="Note",
        required=False,
        max_length=200,
        help_text="Optional.",
    )

    def __init__(self, *args, choices=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["student"].choices = [("", "Choose a student")] + list(choices)


class DirectCorrectionForm(StyledForm):
    reason = forms.CharField(
        label="Reason",
        widget=forms.Textarea(attrs={"rows": 3}),
        error_messages={"required": "Say why you are correcting this register."},
        help_text="Required. This is recorded as a direct correction with no second approver.",
    )


class SchoolUserCreateForm(StyledForm):
    """Admin creates a teacher, parent, or coordinator with a suggested username."""

    role = forms.ChoiceField(
        label="Role",
        choices=[
            (User.Role.TEACHER, "Teacher"),
            (User.Role.PARENT, "Parent"),
            (User.Role.COORDINATOR, "Coordinator"),
        ],
    )
    full_name = forms.CharField(label="Full name", max_length=120)
    username = forms.CharField(
        label="Username",
        max_length=150,
        help_text="Suggested from the name. You can edit it before saving.",
    )
    email = forms.EmailField(label="Email", required=False)
    phone = forms.CharField(label="Phone", required=False)
    employee_code = forms.CharField(
        label="Employee code",
        required=False,
        help_text="Teachers only. Defaults to the username if left blank.",
    )
    subjects = forms.ModelMultipleChoiceField(
        label="Subjects",
        queryset=Subject.unscoped.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "choice-list"}),
        help_text="Teachers only.",
    )
    sections = forms.ModelMultipleChoiceField(
        label="Class teacher for",
        queryset=Section.unscoped.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "choice-list"}),
        help_text="Teachers only.",
    )
    students = forms.ModelMultipleChoiceField(
        label="Children",
        queryset=Student.unscoped.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "choice-list"}),
        help_text="Parents only.",
    )

    def __init__(self, *args, school, **kwargs):
        self.school = school
        super().__init__(*args, **kwargs)
        self.fields["subjects"].queryset = Subject.objects.filter(
            school=school, archived_at__isnull=True
        ).order_by("name")
        self.fields["sections"].queryset = Section.objects.filter(
            school=school, archived_at__isnull=True
        )
        self.fields["sections"].label_from_instance = lambda s: s.label
        self.fields["students"].queryset = Student.objects.filter(
            school=school, archived_at__isnull=True
        ).select_related("section")
        self.fields["students"].label_from_instance = (
            lambda student: f"{student.full_name} · {student.section.label}"
        )
        apply_widget_state(self)

    def clean_full_name(self):
        name = " ".join(self.cleaned_data["full_name"].split())
        if len(name) < 2:
            raise ValidationError("Enter the person’s full name.")
        return name

    def clean_username(self):
        return (self.cleaned_data.get("username") or "").strip()

    def clean_phone(self):
        return clean_phone(self.cleaned_data.get("phone", ""))

    def clean_email(self):
        return (self.cleaned_data.get("email") or "").strip().lower()

    def clean(self):
        cleaned = super().clean()
        role = cleaned.get("role")
        if role == User.Role.PARENT and not cleaned.get("students"):
            # Links optional at create; admin can add later.
            pass
        return cleaned
