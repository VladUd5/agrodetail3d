from django.urls import path

from . import import_views, views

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

for kind, prefix in (("product", "products"), ("service", "services")):
    options = {"product": kind == "product"}
    urlpatterns += [
        path(f"account/{prefix}/", views.offer_list, options, name=f"{kind}-list"),
        path(
            f"account/{prefix}/import/", import_views.import_upload, options, name=f"{kind}-import"
        ),
        path(
            f"account/{prefix}/import/<uuid:pk>/",
            import_views.import_preview,
            options,
            name=f"{kind}-import-preview",
        ),
        path(
            f"account/{prefix}/import/<uuid:pk>/confirm/",
            import_views.import_confirm,
            options,
            name=f"{kind}-import-confirm",
        ),
        path(f"account/{prefix}/new/", views.offer_edit, options, name=f"{kind}-create"),
        path(f"account/{prefix}/<uuid:pk>/edit/", views.offer_edit, options, name=f"{kind}-edit"),
        path(
            f"account/{prefix}/<uuid:pk>/publish/",
            views.offer_publication,
            {**options, "active": True},
            name=f"{kind}-publish",
        ),
        path(
            f"account/{prefix}/<uuid:pk>/unpublish/",
            views.offer_publication,
            {**options, "active": False},
            name=f"{kind}-unpublish",
        ),
    ]
