from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_http_methods, require_safe

from apps.catalog.views import part_detail, part_list

from .forms import MachineInstanceForm
from .permissions import fleet_machines_for

private_response = cache_control(private=True, no_store=True)


@require_safe
@private_response
@login_required
def fleet_list(request: HttpRequest) -> HttpResponse:
    return render(
        request,
        "accounts/fleet_list.html",
        {"machines": fleet_machines_for(request.user)},
    )


@require_http_methods(["GET", "HEAD", "POST"])
@private_response
@login_required
def fleet_form(request: HttpRequest, pk: UUID | None = None) -> HttpResponse:
    machine = None
    if pk is not None:
        machine = fleet_machines_for(request.user).filter(pk=pk).first()
        if machine is None:
            return render(request, "404.html", status=404)

    form = MachineInstanceForm(request.POST if request.method == "POST" else None, instance=machine)
    if form.is_valid():
        saved = form.save(commit=False)
        if machine is None:
            assert request.user.is_authenticated
            saved.owner = request.user
        saved.save()
        messages.success(
            request, "Машина добавлена в парк." if machine is None else "Изменения сохранены."
        )
        return redirect("accounts:dashboard")

    return render(
        request, "accounts/fleet_form.html", {"form": form, "editing": machine is not None}
    )


@require_safe
@private_response
@login_required
def fleet_catalog(request: HttpRequest, pk: UUID) -> HttpResponse:
    machine = fleet_machines_for(request.user).filter(pk=pk).first()
    if machine is not None:
        try:
            return part_list(request, fleet_machine=machine)
        except Http404:
            pass
    return render(request, "404.html", status=404)


@require_safe
@private_response
@login_required
def fleet_part(request: HttpRequest, pk: UUID, part_id: UUID) -> HttpResponse:
    machine = fleet_machines_for(request.user).filter(pk=pk).first()
    if machine is not None:
        try:
            return part_detail(request, part_id, fleet_machine=machine)
        except Http404:
            pass
    return render(request, "404.html", status=404)
