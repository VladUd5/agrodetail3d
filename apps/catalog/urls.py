from django.urls import path

from . import views

app_name = "catalog"

urlpatterns = [
    path("catalog/", views.part_list, name="list"),
    path("parts/<uuid:pk>/", views.part_detail, name="detail"),
]
