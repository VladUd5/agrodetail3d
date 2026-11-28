from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from django.db.models import Case, Exists, OuterRef, Q, QuerySet, Value, When

from .models import Compatibility, MachineModel, Part

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations


class CompatibilityFields(TypedDict):
    compatibility_status: str


def _numeric_serial(serial: int | str | None) -> int | None:
    if isinstance(serial, str):
        digits = serial.strip()
        if not digits.isascii() or not digits.isdecimal():
            return None
        digits = digits.lstrip("0") or "0"
        if len(digits) > 19:
            return None
        serial = int(digits)
    if serial is None or not 0 <= serial <= 2**63 - 1:
        return None
    return serial


def with_compatibility(
    parts: QuerySet[Part], *, machine_model: MachineModel, serial: int | str | None = None
) -> QuerySet[WithAnnotations[Part, CompatibilityFields]]:
    """Annotate the same compatibility decision for a single part or a whole result set."""
    status = Compatibility.Status
    numeric = _numeric_serial(serial)
    rules = Compatibility.objects.filter(part_id=OuterRef("pk"), machine_model=machine_model)
    whole_model = Q(serial_from__isnull=True, serial_to__isnull=True)
    if numeric is None:
        applicable = rules.filter(whole_model)
        uncertain = rules.exclude(whole_model).exclude(status=status.VERIFIED)
    else:
        applicable = rules.filter(
            (Q(serial_from__isnull=True) | Q(serial_from__lte=numeric))
            & (Q(serial_to__isnull=True) | Q(serial_to__gte=numeric))
        )
        uncertain = applicable.exclude(whole_model).filter(status=status.UNKNOWN)

    return parts.annotate(
        compatibility_status=Case(
            When(
                Exists(applicable.filter(status=status.INCOMPATIBLE)),
                then=Value(status.INCOMPATIBLE),
            ),
            When(
                Exists(applicable.filter(status=status.VERIFIED)) & ~Exists(uncertain),
                then=Value(status.VERIFIED),
            ),
            default=Value(status.UNKNOWN),
        )
    )


def compatibility_for(
    *, part: Part, machine_model: MachineModel, serial: int | str | None = None
) -> Compatibility.Status:
    """Resolve evidence for this pair only, never through aliases or related parts."""
    parts = with_compatibility(
        Part.objects.filter(pk=part.pk), machine_model=machine_model, serial=serial
    )
    decision = parts.values_list("compatibility_status", flat=True).first()
    return Compatibility.Status(decision) if decision is not None else Compatibility.Status.UNKNOWN
