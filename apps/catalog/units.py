from decimal import Decimal

from django.db import models


class Unit(models.TextChoices):
    MM = "mm", "мм"
    CM = "cm", "см"
    M = "m", "м"
    INCH = "in", "дюйм"
    G = "g", "г"
    KG = "kg", "кг"
    UNITLESS = "unitless", "Без единицы"


CANONICAL_UNITS = (Unit.MM, Unit.KG, Unit.UNITLESS)
CANONICAL_UNIT_CHOICES = [(unit.value, unit.label) for unit in CANONICAL_UNITS]
_CONVERSIONS = {
    Unit.MM: (Unit.MM, Decimal("1")),
    Unit.CM: (Unit.MM, Decimal("10")),
    Unit.M: (Unit.MM, Decimal("1000")),
    Unit.INCH: (Unit.MM, Decimal("25.4")),
    Unit.G: (Unit.KG, Decimal("0.001")),
    Unit.KG: (Unit.KG, Decimal("1")),
    Unit.UNITLESS: (Unit.UNITLESS, Decimal("1")),
}


def to_canonical(value: Decimal, source_unit: str, canonical_unit: str) -> Decimal:
    destination, factor = _CONVERSIONS[Unit(source_unit)]
    if destination != canonical_unit:
        raise ValueError("Единица измерения несовместима с параметром.")
    return value * factor
