from uuid import UUID

from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_safe

from .permissions import organizations_for


@require_safe
@cache_control(private=True, no_store=True)
def organization_list(request: HttpRequest) -> HttpResponse:
    if not request.user.is_authenticated:
        return render(request, "404.html", status=404)
    return render(
        request,
        "accounts/organization_list.html",
        {"organizations": organizations_for(request.user)},
    )


@require_safe
@cache_control(private=True, no_store=True)
def organization_detail(request: HttpRequest, pk: UUID) -> HttpResponse:
    organization = organizations_for(request.user).filter(pk=pk).first()
    if organization is None:
        return render(request, "404.html", status=404)
    return render(request, "accounts/organization_detail.html", {"organization": organization})
