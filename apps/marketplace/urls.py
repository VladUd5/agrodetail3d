from django.urls import path

from . import views

app_name = "marketplace"

urlpatterns = [
    path("account/providers/", views.provider_list, name="dashboard"),
    path(
        "account/providers/<uuid:organization_id>/<str:kind>/",
        views.profile_edit,
        name="profile-edit",
    ),
    path(
        "account/providers/<uuid:organization_id>/<str:kind>/submit/",
        views.profile_submit,
        name="profile-submit",
    ),
    path(
        "account/providers/<uuid:organization_id>/workshop/equipment/add/",
        views.equipment_edit,
        name="equipment-add",
    ),
    path(
        "account/providers/<uuid:organization_id>/workshop/equipment/<uuid:pk>/",
        views.equipment_edit,
        name="equipment-edit",
    ),
    path(
        "account/providers/<uuid:organization_id>/workshop/equipment/<uuid:pk>/submit/",
        views.equipment_submit,
        name="equipment-submit",
    ),
    path("sellers/", views.public_list, {"kind": "seller"}, name="seller-list"),
    path("sellers/<uuid:pk>/", views.public_detail, {"kind": "seller"}, name="seller-detail"),
    path("workshops/", views.public_list, {"kind": "workshop"}, name="workshop-list"),
    path("workshops/<uuid:pk>/", views.public_detail, {"kind": "workshop"}, name="workshop-detail"),
]
