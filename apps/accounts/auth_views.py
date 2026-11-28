from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.views import INTERNAL_RESET_SESSION_TOKEN, PasswordResetConfirmView
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from django.views.generic import FormView

from .forms import AccountEmailForm
from .models import User
from .services import (
    complete_registration,
    pending_registration,
    request_password_reset,
    request_registration,
)


@method_decorator(sensitive_post_parameters(), name="dispatch")
class RegistrationRequestView(FormView):
    form_class = AccountEmailForm
    template_name = "accounts/register.html"
    success_url = reverse_lazy("accounts:email-sent")

    def form_valid(self, form: AccountEmailForm) -> HttpResponse:
        request_registration(form.cleaned_data["email"])
        return super().form_valid(form)


@method_decorator(sensitive_post_parameters(), name="dispatch")
class PasswordResetRequestView(FormView):
    form_class = AccountEmailForm
    template_name = "accounts/password_reset.html"
    success_url = reverse_lazy("accounts:email-sent")

    def form_valid(self, form: AccountEmailForm) -> HttpResponse:
        request_password_reset(form.cleaned_data["email"])
        return super().form_valid(form)


@sensitive_post_parameters()
@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def registration_confirm(request: HttpRequest, token: str) -> HttpResponse:
    registration = pending_registration(token)
    form = None
    if registration is not None:
        form = SetPasswordForm(
            User(email=registration.email), data=request.POST if request.method == "POST" else None
        )
        if form.is_valid():
            if complete_registration(token, form.cleaned_data["new_password1"]):
                return redirect("accounts:password-ready")
            form = None

    return render(request, "accounts/registration_confirm.html", {"form": form})


class AccountPasswordResetConfirmView(PasswordResetConfirmView):
    template_name = "accounts/password_reset_confirm.html"
    success_url = reverse_lazy("accounts:password-ready")

    def get_user(self, uidb64: str) -> User | None:
        user = super().get_user(uidb64)
        if user is None or not user.is_active or not user.has_usable_password():
            return None
        return user

    @transaction.atomic
    def form_valid(self, form: SetPasswordForm) -> HttpResponse:
        user = User.objects.select_for_update().filter(pk=form.user.pk, is_active=True).first()
        token = self.request.session.get(INTERNAL_RESET_SESSION_TOKEN)
        if (
            user is None
            or not user.has_usable_password()
            or not self.token_generator.check_token(user, token)
        ):
            self.validlink = False
            return self.render_to_response(self.get_context_data())

        self.user = form.user = user
        return super().form_valid(form)
