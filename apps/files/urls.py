from django.urls import path

from . import views

app_name = "files"

urlpatterns = [
    path("", views.upload, name="upload"),
    path("<uuid:asset_id>/", views.detail, name="detail"),
    path("<uuid:asset_id>/download/", views.download, name="download"),
]
