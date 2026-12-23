"""Forgot password pages. Open to signed-out visitors."""

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.views import PasswordResetConfirmView
from django.core.cache import cache
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.views.decorators.http import require_GET, require_http_methods

from ..forms import WidgetStyleMixin, apply_widget_state
from ..password_reset import finish_reset, may_reset, request_links
from ..signals import client_ip

# A whole school can share one internet address, so this is generous.
REQUESTS_PER_HOUR = 40


class ForgotPasswordForm(WidgetStyleMixin, forms.Form):
    login = forms.CharField(
        label="Username or email",
        max_length=254,
        error_messages={"required": "Enter your username or email."},
        widget=forms.TextInput(
            attrs={
                "autofocus": True,
                "autocomplete": "username",
                "autocapitalize": "none",
                "spellcheck": "false",
            }
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        apply_widget_state(self)


class NewPasswordForm(WidgetStyleMixin, SetPasswordForm):
    pass


def reset_available(request):
    """Platform staff have no email on file, so their own address does not offer this."""
    return getattr(request, "school", None) is not None or bool(
        getattr(settings, "PLATFORM_HOSTED", False)
    )


def _too_many(request):
    key = f"pwreset-ip:{client_ip(request)}"
    cache.add(key, 0, 60 * 60)
    try:
        return cache.incr(key) > REQUESTS_PER_HOUR
    except ValueError:  # expired between the two calls
        return False


@require_http_methods(["GET", "POST"])
def forgot_password(request):
    if not reset_available(request):
        raise Http404
    form = ForgotPasswordForm(request.POST or None)
    status = 200
    if request.method == "POST" and form.is_valid():
        if _too_many(request):
            form.add_error(None, "Too many requests from this connection. Try again in an hour.")
            status = 429
        else:
            request_links(form.cleaned_data["login"], request.school)
            return redirect("password_reset_sent")
    return render(request, "password_reset.html", {"form": form}, status=status)


@require_GET
def forgot_password_sent(request):
    if not reset_available(request):
        raise Http404
    return render(
        request, "password_reset_sent.html", {"minutes": settings.PASSWORD_RESET_TIMEOUT // 60}
    )


class ResetPasswordView(PasswordResetConfirmView):
    template_name = "password_reset_confirm.html"
    form_class = NewPasswordForm
    success_url = reverse_lazy("login")

    def get_user(self, uidb64):
        user = super().get_user(uidb64)
        return user if may_reset(user, getattr(self.request, "school", None)) else None

    def form_valid(self, form):
        response = super().form_valid(form)
        finish_reset(self.user, self.request)
        messages.success(self.request, "Your password is changed. Sign in with the new one.")
        return response
