from django.contrib import admin
from django.urls import include, path
from django.views.generic import TemplateView

from .views import health

urlpatterns = [
    path("", TemplateView.as_view(template_name="home.html"), name="home"),
    path("health/", health, name="health"),
    path("account/", include("apps.accounts.urls")),
    path("account/requests/", include("apps.requests.urls")),
    path("", include("apps.catalog.urls")),
    path("", include("apps.marketplace.urls")),
    path("api/v1/files/", include("apps.files.urls")),
    path("admin/", admin.site.urls),
]
