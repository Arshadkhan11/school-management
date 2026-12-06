from django.conf import settings
from django.contrib.auth import logout
from django.contrib.auth.views import LoginView
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from ..demo import DEMO_LOGINS
from ..forms import SignInForm


class SignInView(LoginView):
    template_name = "login.html"
    authentication_form = SignInForm
    redirect_authenticated_user = True

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Never show passwords. Usernames only when explicitly enabled for local DEBUG.
        show = bool(getattr(settings, "SHOW_DEMO_LOGINS", False))
        context["show_demo_logins"] = show
        context["demo_logins"] = DEMO_LOGINS if show else ()
        # Private Cursor-hosted app: show fixed demo credentials so every role can be checked.
        hosted = bool(getattr(settings, "PLATFORM_HOSTED", False))
        context["show_hosted_demo_logins"] = hosted
        if hosted:
            from school.hosted_demo import HOSTED_DEMO_LOGINS, HOSTED_DEMO_PASSWORD

            context["hosted_demo_logins"] = HOSTED_DEMO_LOGINS
            context["hosted_demo_password"] = HOSTED_DEMO_PASSWORD
        else:
            context["hosted_demo_logins"] = ()
            context["hosted_demo_password"] = ""
        return context

    def form_invalid(self, form):
        # Unknown username and a wrong password render the same page.
        if form.non_field_errors():
            context = self.get_context_data(form=self.authentication_form(request=self.request))
            context["form_error"] = "That username or password is not right. Try again."
            return self.render_to_response(context)
        return super().form_invalid(form)


@require_POST
def logout_view(request):
    logout(request)
    return redirect("login")


def _error_context(request):
    school = getattr(request, "school", None) or getattr(getattr(request, "user", None), "school", None)
    return {
        "school_name": school.name if school else "",
        "contact_office": "Contact your school office",
    }


def forbidden_page(request, exception=None):
    return render(
        request,
        "403.html",
        {
            **_error_context(request),
            "title": "You do not have access to that page.",
            "message": "You are signed in, but this page is not open to your role. Go back or contact your school office.",
        },
        status=403,
    )


def not_found_page(request, exception):
    return render(
        request,
        "404.html",
        {
            **_error_context(request),
            "title": "That page is not here.",
            "message": "Check the address, go back, or contact your school office if you expected to find something here.",
        },
        status=404,
    )


def server_error_page(request):
    return render(
        request,
        "500.html",
        {
            **_error_context(request),
            "title": "Something went wrong",
            "message": "Please try again in a moment. If it keeps happening, contact your school office.",
        },
        status=500,
    )
