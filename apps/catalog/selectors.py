from collections import defaultdict
from decimal import Decimal

from django.db.models import BooleanField, Exists, ExpressionWrapper, OuterRef, Q, QuerySet

from .compatibility import with_compatibility
from .models import (
    AttributeDefinition,
    Category,
    Compatibility,
    MachineModel,
    Manufacturer,
    Part,
    PartAlias,
    PartAttribute,
)
from .normalization import normalize_article, normalize_name


def published_parts() -> QuerySet[Part]:
    return Part.objects.filter(publication_state=Part.PublicationState.PUBLISHED)


def for_machine(
    parts: QuerySet[Part], machine: MachineModel, *, serial: str | None = None
) -> QuerySet[Part]:
    return with_compatibility(parts, machine_model=machine, serial=serial).exclude(
        compatibility_status=Compatibility.Status.INCOMPATIBLE
    )


def _category_branch(category: Category) -> set[int]:
    children: dict[int | None, list[int]] = defaultdict(list)
    for pk, parent_id in Category.objects.values_list("pk", "parent_id"):
        children[parent_id].append(pk)

    pending = [category.pk]
    branch: set[int] = set()
    while pending:
        pk = pending.pop()
        if pk not in branch:
            branch.add(pk)
            pending.extend(children.get(pk, ()))
    return branch


def _search(parts: QuerySet[Part], query: str) -> QuerySet[Part]:
    article = normalize_article(query)
    phrase = normalize_name(query)
    aliases = PartAlias.objects.filter(part_id=OuterRef("pk"))
    exact = Q(normalized_no=article) | Q(
        Exists(aliases.filter(kind=PartAlias.Kind.ARTICLE, normalized_value=article))
    )
    synonyms = aliases.filter(kind=PartAlias.Kind.SYNONYM, normalized_value__contains=phrase)
    attributes = PartAttribute.objects.filter(part_id=OuterRef("pk"), text_value__icontains=phrase)
    return (
        parts.annotate(exact_match=ExpressionWrapper(exact, output_field=BooleanField()))
        .filter(
            Q(exact_match=True)
            | Q(name__icontains=phrase)
            | Q(manufacturer__normalized_name__contains=phrase)
            | Q(Exists(synonyms))
            | Q(Exists(attributes))
        )
        .order_by("-exact_match", "name", "pk")
    )


def _match_machine_type(machine_type: str) -> Exists:
    model_block = Compatibility.objects.filter(
        part_id=OuterRef("part_id"),
        machine_model_id=OuterRef("machine_model_id"),
        status=Compatibility.Status.INCOMPATIBLE,
        serial_from__isnull=True,
        serial_to__isnull=True,
    )
    return Exists(
        Compatibility.objects.filter(
            part_id=OuterRef("pk"), machine_model__machine_type=machine_type
        )
        .exclude(status=Compatibility.Status.INCOMPATIBLE)
        .filter(~Exists(model_block))
    )


def select_catalog(
    *,
    q: str,
    category: Category | None,
    manufacturer: Manufacturer | None,
    machine: MachineModel | None,
    machine_type: str,
    parameter: AttributeDefinition | None,
    min_value: Decimal | None,
    max_value: Decimal | None,
    serial: str | None = None,
) -> QuerySet[Part]:
    parts = published_parts().select_related("manufacturer", "category")
    if q:
        parts = _search(parts, q)
    if category:
        parts = parts.filter(category_id__in=_category_branch(category))
    if manufacturer:
        parts = parts.filter(manufacturer=manufacturer)
    if machine:
        parts = for_machine(parts, machine, serial=serial)
    elif machine_type:
        parts = parts.filter(_match_machine_type(machine_type))
    if parameter:
        measurements = PartAttribute.objects.filter(
            part_id=OuterRef("pk"), definition=parameter, numeric_value__isnull=False
        )
        if min_value is not None:
            measurements = measurements.filter(numeric_value__gte=min_value)
        if max_value is not None:
            measurements = measurements.filter(numeric_value__lte=max_value)
        parts = parts.filter(Exists(measurements))
    return parts
