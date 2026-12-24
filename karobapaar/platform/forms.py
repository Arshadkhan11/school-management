from django import forms

from school.forms import StyledForm
from school.models import User


class SchoolCreateForm(StyledForm):
    name = forms.CharField(label="School name", max_length=120)
    slug = forms.SlugField(label="Subdomain", max_length=40, help_text="Used as sunrise.example.com.")


class SchoolUpdateForm(StyledForm):
    name = forms.CharField(label="School name", max_length=120)
    notes = forms.CharField(label="Notes", required=False, widget=forms.Textarea(attrs={"rows": 3}))
    grace_days = forms.IntegerField(label="Grace days", min_value=0, max_value=90)
    ai_monthly_questions = forms.IntegerField(
        label="AI questions a month",
        min_value=0,
        max_value=100000,
        required=False,
        help_text="For teachers, shared by the whole school. 0 turns AI off. Before turning it on, "
        "publish the newest privacy notice so parents can choose again.",
    )


class PaymentForm(StyledForm):
    amount = forms.DecimalField(label="Amount", min_value=0.01, decimal_places=2, max_digits=10)
    reference = forms.CharField(label="Reference", max_length=120, help_text="A cheque number, transfer id, or note.")
    months = forms.IntegerField(label="Months", min_value=1, max_value=36)


class SchoolUserForm(StyledForm):
    full_name = forms.CharField(label="Full name", max_length=120)
    role = forms.ChoiceField(label="Role", choices=[(role.value, role.label) for role in User.Role if role.value in User.SCHOOL_ROLES])
    email = forms.EmailField(label="Email", required=False)
    phone = forms.CharField(label="Phone", required=False, max_length=20)


class TokenForm(StyledForm):
    name = forms.CharField(label="Token name", max_length=80, help_text="A name you will recognise, such as Postman.")
