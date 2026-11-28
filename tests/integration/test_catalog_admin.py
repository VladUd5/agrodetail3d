from decimal import Decimal

import pytest
from django.urls import reverse

pytestmark = pytest.mark.django_db


def test_catalog_admin_lists_are_available(admin_client):
    for model in ("category", "manufacturer", "machinemodel", "part", "attributedefinition"):
        assert admin_client.get(f"/admin/catalog/{model}/").status_code == 200


def test_catalog_admin_saves_part_with_normalized_inline_value(admin_client):
    from apps.catalog.models import AttributeDefinition, Category, Manufacturer, Part

    category = Category.objects.create(name="Демо: Насосы", slug="demo-pumps")
    manufacturer = Manufacturer.objects.create(name="Демо: Завод")
    definition = AttributeDefinition.objects.create(
        category=category, key="diameter", name="Диаметр", data_type="number", unit="mm"
    )
    response = admin_client.post(
        reverse("admin:catalog_part_add"),
        {
            "category": category.pk,
            "manufacturer": manufacturer.pk,
            "part_no": "Д-01",
            "name": "Демо: корпус",
            "identity_confirmed": "on",
            "risk_level": "UNKNOWN",
            "publication_state": "DRAFT",
            "source": "Демо: тестовое описание",
            "attributes-TOTAL_FORMS": "1",
            "attributes-INITIAL_FORMS": "0",
            "attributes-0-definition": definition.pk,
            "attributes-0-source_numeric_value": "2.54",
            "attributes-0-source_unit": "cm",
            "_save": "1",
        },
    )

    assert response.status_code == 302
    part = Part.objects.get()
    assert part.normalized_no == "д01"
    assert part.attributes.get().numeric_value == Decimal("25.4")
