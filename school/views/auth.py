from django.contrib.auth import logout
from django.contrib.auth.views import LoginView
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from ..demo import DEMO_LOGINS, DEMO_PASSWORD
from ..forms import SignInForm


class SignInView(LoginView):
    template_name = "login.html"
    authentication_form = SignInForm
    redirect_authenticated_user = True

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["demo_logins"] = DEMO_LOGINS
        context["demo_password"] = DEMO_PASSWORD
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


def forbidden_page(request, exception=None):
    return render(request, "403.html", status=403)


def not_found_page(request, exception):
    return render(request, "404.html", status=404)
