from django import forms

from school.forms import StyledForm
from school.models import Section, User

from .models import WorkItem


class LocalDateTimeInput(forms.DateTimeInput):
    input_type = "datetime-local"

    def __init__(self, **kwargs):
        kwargs.setdefault("format", "%Y-%m-%dT%H:%M")
        super().__init__(**kwargs)


class CreateWorkItemForm(StyledForm):
    kind = forms.ChoiceField(label="Kind", choices=WorkItem.Kind.choices)
    title = forms.CharField(
        label="Title",
        max_length=200,
        help_text="For example, Class 6A register for Monday, or Unit test 1 marks for 7A Maths.",
    )
    section = forms.ModelChoiceField(
        label="Section",
        queryset=Section.unscoped.none(),
        required=False,
        help_text="Optional.",
    )
    owner = forms.ModelChoiceField(
        label="Owner",
        queryset=User.objects.none(),
        help_text="The teacher who will submit it. An admin can own a test item too.",
    )
    due_at = forms.DateTimeField(
        label="Due",
        required=False,
        widget=LocalDateTimeInput(),
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"],
        help_text="Optional. Not used to change state.",
    )

    def __init__(self, *args, school, **kwargs):
        self.school = school
        super().__init__(*args, **kwargs)
        self.fields["kind"].error_messages["required"] = "Choose a kind."
        self.fields["title"].error_messages["required"] = "Enter a title."
        self.fields["owner"].error_messages["required"] = "Choose the owner."
        self.fields["section"].queryset = Section.objects.filter(school=school)
        self.fields["section"].empty_label = "No section"
        self.fields["section"].label_from_instance = lambda section: section.label
        self.fields["owner"].queryset = User.objects.filter(
            school=school,
            role__in=(User.Role.ADMIN, User.Role.TEACHER),
        ).order_by("full_name")
        self.fields["owner"].label_from_instance = (
            lambda user: f"{user.full_name} ({user.get_role_display()})"
        )
        self.order_fields(["kind", "title", "section", "owner", "due_at"])


class EditWorkItemForm(StyledForm):
    title = forms.CharField(label="Title", max_length=200)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["title"].error_messages["required"] = "Enter a title."


class ReturnForm(StyledForm):
    note = forms.CharField(
        label="Why are you returning it?",
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="The author will see this on the audit trail.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["note"].error_messages["required"] = "Say why you are returning this."


class PublishForm(StyledForm):
    publish_at = forms.DateTimeField(
        label="Release at",
        required=False,
        widget=LocalDateTimeInput(),
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"],
        help_text="Leave blank to publish now. A future time stays approved until that time. Nothing runs this on a clock yet.",
    )


class CorrectionForm(StyledForm):
    reason = forms.CharField(
        label="Reason for the correction",
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Required. The original stays live until this correction is published.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["reason"].error_messages["required"] = "A correction needs a reason."
