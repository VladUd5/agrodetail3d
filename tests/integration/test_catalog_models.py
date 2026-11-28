from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from apps.catalog.models import (
    AttributeDefinition,
    Category,
    MachineModel,
    Manufacturer,
    Part,
    PartAttribute,
)
from apps.catalog.units import Unit

pytestmark = pytest.mark.django_db


@pytest.fixture
def part():
    return Part.objects.create(
        category=Category.objects.create(name="Демо: Насосы", slug="pumps"),
        manufacturer=Manufacturer.objects.create(name="Демо: Завод А"),
        part_no="АБ‑12 / 3",
        name="Демо: Корпус насоса",
        source="Демо: описание образца",
        identity_confirmed=True,
    )


def make_definition(part, *, unit=Unit.MM):
    return AttributeDefinition.objects.create(
        category=part.category,
        key="size",
        name="Демо: Размер",
        data_type=AttributeDefinition.DataType.NUMBER,
        unit=unit,
    )


def test_category_rejects_ancestor_cycle():
    root = Category.objects.create(name="Демо: Техника", slug="machines")
    child = Category.objects.create(name="Демо: Привод", slug="drive", parent=root)
    root.parent = child

    with pytest.raises(ValidationError, match="цикл"):
        root.save()
    root.refresh_from_db()
    assert root.parent_id is None


def test_category_slug_is_unique():
    Category.objects.create(name="Демо: А", slug="same")
    with pytest.raises(IntegrityError), transaction.atomic():
        Category.objects.create(name="Демо: Б", slug="same")


def test_normalized_manufacturer_and_machine_identity():
    first = Manufacturer.objects.create(name="Демо: Завод А")
    second = Manufacturer.objects.create(name="Демо: Завод Б")
    with pytest.raises(IntegrityError), transaction.atomic():
        Manufacturer.objects.create(name="ДЕМО:   ЗАВОД А")

    MachineModel.objects.create(manufacturer=first, name="Демо 12", machine_type="Трактор")
    MachineModel.objects.create(manufacturer=second, name="Демо 12", machine_type="Трактор")
    with pytest.raises(IntegrityError), transaction.atomic():
        MachineModel.objects.create(manufacturer=first, name="демо   12", machine_type="Трактор")


def test_only_confirmed_article_is_unique_for_same_manufacturer(part):
    assert part.part_no == "АБ‑12 / 3"
    assert part.normalized_no == "аб12/3"
    fields = {
        "category": part.category,
        "manufacturer": part.manufacturer,
        "part_no": "аб-12/3",
        "name": "Демо: близкий артикул",
        "source": "Демо: другой набор",
    }
    draft = Part.objects.create(**fields)
    assert draft.risk_level == Part.RiskLevel.UNKNOWN
    assert draft.publication_state == Part.PublicationState.DRAFT

    draft.identity_confirmed = True
    with pytest.raises(IntegrityError), transaction.atomic():
        draft.save(update_fields=["identity_confirmed"])

    fields["manufacturer"] = Manufacturer.objects.create(name="Демо: Завод Б")
    assert Part.objects.create(**fields, identity_confirmed=True).pk != part.pk


@pytest.mark.parametrize(
    ("canonical", "source", "before", "after"),
    [
        (Unit.MM, Unit.CM, "1.25", "12.5"),
        (Unit.MM, Unit.INCH, "0.125", "3.175"),
        (Unit.MM, Unit.M, "0", "0"),
        (Unit.KG, Unit.G, "0.000001", "0.000000001"),
        (Unit.UNITLESS, Unit.UNITLESS, "2", "2"),
    ],
)
def test_parameter_conversions_preserve_source_and_decimal_value(
    part, canonical, source, before, after
):
    definition = make_definition(part, unit=canonical)
    assert not part.attributes.exists()
    value = PartAttribute.objects.create(
        part=part, definition=definition, source_numeric_value=Decimal(before), source_unit=source
    )
    value.refresh_from_db()
    assert value.numeric_value == Decimal(after)
    assert value.source_numeric_value == Decimal(before)
    assert value.source_unit == source


@pytest.mark.parametrize(
    "fields",
    [
        {"source_numeric_value": Decimal("1"), "source_unit": "kg"},
        {"source_numeric_value": Decimal("1")},
        {"source_unit": "mm"},
        {"source_numeric_value": Decimal("1"), "source_unit": "mm", "text_value": "1"},
    ],
)
def test_numeric_parameter_rejects_wrong_shape_or_unit(part, fields):
    definition = make_definition(part)
    with pytest.raises(ValidationError):
        PartAttribute.objects.create(part=part, definition=definition, **fields)


def test_text_attribute_has_no_unit_and_cannot_be_duplicated(part):
    definition = AttributeDefinition.objects.create(
        category=part.category, key="material", name="Материал", data_type="text"
    )
    value = PartAttribute.objects.create(part=part, definition=definition, text_value="Сталь")
    assert value.numeric_value is None
    with pytest.raises(IntegrityError), transaction.atomic():
        PartAttribute.objects.create(part=part, definition=definition, text_value="Другой материал")
    with pytest.raises(ValidationError):
        PartAttribute.objects.create(
            part=part, definition=definition, text_value="Сталь", source_unit=Unit.MM
        )


def test_attribute_definition_must_belong_to_part_category(part):
    other_category = Category.objects.create(name="Демо: Другое", slug="other")
    definition = AttributeDefinition.objects.create(
        category=other_category, key="size", name="Демо: Размер", data_type="text"
    )
    with pytest.raises(ValidationError, match="категор"):
        PartAttribute.objects.create(part=part, definition=definition, text_value="Малая")


def test_definition_and_part_cannot_invalidate_existing_attribute(part):
    definition = make_definition(part)
    value = PartAttribute.objects.create(
        part=part, definition=definition, source_numeric_value=Decimal("2"), source_unit=Unit.CM
    )

    definition.unit = Unit.KG
    with pytest.raises(ValidationError):
        definition.save(update_fields=["unit"])
    part.category = Category.objects.create(name="Демо: Другое", slug="other")
    with pytest.raises(ValidationError):
        part.save(update_fields=["category"])
    value.refresh_from_db()
    assert value.numeric_value == Decimal("20")
