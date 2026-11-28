from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from django.core.paginator import InvalidPage, Paginator
from django.http import Http404, HttpRequest, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_safe

from apps.marketplace.offer_selectors import public_products

from .compatibility import compatibility_for
from .forms import CatalogFilterForm, MachineFilterForm
from .selectors import for_machine, published_parts, select_catalog

if TYPE_CHECKING:
    from apps.accounts.models import MachineInstance

PAGE_SIZE = 20
FLEET_QUERY_FIELDS = (CatalogFilterForm.base_fields.keys() - {"machine", "machine_type"}) | {"page"}


def _catalog_query(request: HttpRequest, *, fixed_machine: bool) -> QueryDict:
    if not fixed_machine:
        return request.GET
    query = request.GET.copy()
    for key in query.keys() - FLEET_QUERY_FIELDS:
        query.pop(key)
    return query


@require_safe
def part_list(
    request: HttpRequest, *, fleet_machine: MachineInstance | None = None
) -> HttpResponse:
    query = _catalog_query(request, fixed_machine=fleet_machine is not None)
    form = CatalogFilterForm(query, fixed_machine=fleet_machine is not None)
    context = {"form": form, "fleet_machine": fleet_machine, "catalog_query": query}
    if not form.is_valid():
        return render(request, "catalog/part_list.html", context, status=400)

    filters = form.cleaned_data.copy()
    serial = None
    if fleet_machine is not None:
        filters.update(machine=fleet_machine.machine_model, machine_type="")
        serial = fleet_machine.serial or None
    parts = select_catalog(**filters, serial=serial)
    try:
        page = Paginator(parts, PAGE_SIZE).page(query.get("page", 1))
    except InvalidPage as exc:
        raise Http404 from exc

    return render(
        request,
        "catalog/part_list.html",
        {
            **context,
            "page_obj": page,
            "filtered": any(value is not None and value != "" for value in filters.values()),
            "machine": filters["machine"],
            "machine_type": filters["machine_type"],
        },
    )


@require_safe
def part_detail(
    request: HttpRequest, pk: UUID, *, fleet_machine: MachineInstance | None = None
) -> HttpResponse:
    part = get_object_or_404(published_parts().select_related("category", "manufacturer"), pk=pk)
    query = _catalog_query(request, fixed_machine=fleet_machine is not None)
    form = None
    serial = None
    if fleet_machine is not None:
        machine = fleet_machine.machine_model
        serial = fleet_machine.serial or None
    else:
        form = MachineFilterForm(query)
        if not form.is_valid():
            return render(
                request,
                "catalog/part_detail.html",
                {"part": part, "machine_form": form, "catalog_query": query},
                status=400,
            )
        machine = form.cleaned_data["machine"]

    rules = part.compatibilities.select_related("machine_model__manufacturer", "source").order_by(
        "machine_model__name", "serial_from", "serial_to", "pk"
    )
    related_parts = published_parts()
    decision = None
    if machine:
        rules = rules.filter(machine_model=machine)
        related_parts = for_machine(related_parts, machine, serial=serial)
        decision = compatibility_for(part=part, machine_model=machine, serial=serial)

    relations = (
        part.outgoing_relations.filter(verified=True, target_part__in=related_parts)
        .select_related("target_part", "source")
        .order_by("target_part__name", "pk")
    )
    return render(
        request,
        "catalog/part_detail.html",
        {
            "part": part,
            "fleet_machine": fleet_machine,
            "catalog_query": query,
            "machine_form": form,
            "machine": machine,
            "decision": decision,
            "rules": rules,
            "aliases": part.aliases.select_related("source").order_by("kind", "value"),
            "attributes": part.attributes.select_related("definition").order_by("definition__name"),
            "relations": relations,
            "products": public_products().filter(part=part),
        },
    )
