from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path
from django.views.decorators.cache import never_cache
from django.views.generic import TemplateView

from . import auth_views, fleet_views, views
from .forms import EmailAuthenticationForm

app_name = "accounts"

urlpatterns = [
    path("", fleet_views.fleet_list, name="dashboard"),
    path("fleet/add/", fleet_views.fleet_form, name="fleet-add"),
    path("fleet/<uuid:pk>/edit/", fleet_views.fleet_form, name="fleet-edit"),
    path("fleet/<uuid:pk>/catalog/", fleet_views.fleet_catalog, name="fleet-catalog"),
    path("fleet/<uuid:pk>/catalog/<uuid:part_id>/", fleet_views.fleet_part, name="fleet-part"),
    path("register/", never_cache(auth_views.RegistrationRequestView.as_view()), name="register"),
    path(
        "register/confirm/<str:token>/",
        auth_views.registration_confirm,
        name="registration-confirm",
    ),
    path(
        "login/",
        LoginView.as_view(
            template_name="accounts/login.html", authentication_form=EmailAuthenticationForm
        ),
        name="login",
    ),
    path("logout/", LogoutView.as_view(next_page="home"), name="logout"),
    path(
        "password/reset/",
        never_cache(auth_views.PasswordResetRequestView.as_view()),
        name="password-reset",
    ),
    path(
        "password/reset/confirm/<uidb64>/<token>/",
        auth_views.AccountPasswordResetConfirmView.as_view(),
        name="password-reset-confirm",
    ),
    path(
        "email-sent/",
        TemplateView.as_view(template_name="accounts/email_sent.html"),
        name="email-sent",
    ),
    path(
        "password-ready/",
        TemplateView.as_view(template_name="accounts/password_ready.html"),
        name="password-ready",
    ),
    path("organizations/", views.organization_list, name="organization-list"),
    path("organizations/<uuid:pk>/", views.organization_detail, name="organization-detail"),
]
