import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse

pytestmark = pytest.mark.django_db


def test_compatibility_admin_is_registered(admin_client):
    assert admin_client.get("/admin/catalog/compatibility/").status_code == 200


@pytest.fixture
def catalog(admin_user):
    from apps.catalog.models import CatalogSource, Category, MachineModel, Manufacturer, Part

    brand = Manufacturer.objects.create(name="Демо: производитель")
    part = Part.objects.create(
        category=Category.objects.create(name="Демо: Насосы", slug="demo-pumps"),
        manufacturer=brand,
        name="Демо: насос",
        part_no="A-17",
        identity_confirmed=True,
        source="Демо: паспорт детали",
    )
    machine = MachineModel.objects.create(
        manufacturer=brand, name="Демо: Т-17", machine_type="Демо: трактор"
    )
    source = CatalogSource.objects.create(title="Демо: сборник", reference="Демо: выпуск 1")
    return part, machine, source, admin_user


def decision(catalog, status, **scope):
    from apps.catalog.models import Compatibility

    part, machine, source, reviewer = catalog
    return Compatibility.objects.create(
        part=part,
        machine_model=machine,
        status=status,
        source=source,
        reviewer=reviewer,
        evidence="Демо: таблица 1",
        **scope,
    )


def test_aliases_and_analogs_do_not_imply_compatibility(catalog):
    from apps.catalog.compatibility import compatibility_for
    from apps.catalog.models import Part, PartAlias, PartRelation

    part, machine, source, _ = catalog
    alias = PartAlias.objects.create(
        part=part, kind=PartAlias.Kind.ARTICLE, value=" AB‑12 / 3 ", source=source
    )
    synonym = PartAlias.objects.create(
        part=part, kind=PartAlias.Kind.SYNONYM, value=" Насос   Резервный ", source=source
    )
    analog = Part.objects.create(
        category=part.category,
        manufacturer=part.manufacturer,
        name="Демо: аналог",
        part_no="A-18",
        source="Демо: справочник",
    )
    PartRelation.objects.create(
        source_part=part,
        target_part=analog,
        kind=PartRelation.Kind.ANALOGUE,
        source=source,
        verified=True,
        evidence="Демо: таблица аналогов",
    )
    decision((analog, *catalog[1:]), "VERIFIED")

    assert alias.normalized_value == "ab12/3"
    assert synonym.normalized_value == "насос резервный"
    assert compatibility_for(part=part, machine_model=machine) == "UNKNOWN"
    with pytest.raises(IntegrityError), transaction.atomic():
        PartAlias.objects.create(
            part=part, kind=PartAlias.Kind.ARTICLE, value="ab12/3", source=source
        )


def test_serial_ranges_fail_closed_and_incompatibility_has_priority(catalog):
    from apps.catalog.compatibility import compatibility_for

    part, machine, *_ = catalog
    decision(catalog, "VERIFIED")
    decision(catalog, "INCOMPATIBLE", serial_from=100, serial_to=200)
    decision(catalog, "VERIFIED", serial_from=120, serial_to=180)
    decision(catalog, "UNKNOWN", serial_from=220, serial_to=240)

    for serial, expected in (
        (None, "UNKNOWN"),
        ("ABC-0150", "UNKNOWN"),
        (99, "VERIFIED"),
        ("00100", "INCOMPATIBLE"),
        (150, "INCOMPATIBLE"),
        (200, "INCOMPATIBLE"),
        (201, "VERIFIED"),
        (230, "UNKNOWN"),
    ):
        assert compatibility_for(part=part, machine_model=machine, serial=serial) == expected


def test_model_wide_incompatibility_overrides_serial_match(catalog):
    from apps.catalog.compatibility import compatibility_for

    part, machine, *_ = catalog
    decision(catalog, "INCOMPATIBLE")
    decision(catalog, "VERIFIED", serial_from=100)
    assert compatibility_for(part=part, machine_model=machine, serial=101) == "INCOMPATIBLE"


def test_open_range_does_not_verify_without_serial_or_beyond_boundary(catalog):
    from apps.catalog.compatibility import compatibility_for

    part, machine, *_ = catalog
    decision(catalog, "VERIFIED", serial_to=100)
    assert compatibility_for(part=part, machine_model=machine) == "UNKNOWN"
    assert compatibility_for(part=part, machine_model=machine, serial=100) == "VERIFIED"
    assert compatibility_for(part=part, machine_model=machine, serial=101) == "UNKNOWN"


def test_decision_requires_evidence_source_and_reviewer(catalog):
    from apps.catalog.models import Compatibility

    part, machine, source, reviewer = catalog
    for status in ("VERIFIED", "INCOMPATIBLE"):
        for replacement in ({"evidence": " "}, {"source": None}, {"reviewer": None}):
            fields = {"source": source, "reviewer": reviewer, "evidence": "Демо: вывод"}
            fields.update(replacement)
            with pytest.raises(ValidationError):
                Compatibility.objects.create(
                    part=part, machine_model=machine, status=status, **fields
                )


def test_unknown_explicitly_allows_missing_evidence_and_scope_is_unique(catalog):
    from apps.catalog.models import Compatibility

    part, machine, *_ = catalog
    record = Compatibility.objects.create(part=part, machine_model=machine)

    assert record.status == "UNKNOWN"
    with pytest.raises(IntegrityError), transaction.atomic():
        decision(catalog, "VERIFIED")
    with pytest.raises(ValidationError):
        decision(catalog, "UNKNOWN", serial_from=200, serial_to=100)


def test_admin_saves_source_and_adjudicated_pair(admin_client, catalog):
    from apps.catalog.compatibility import compatibility_for

    part, machine, source, reviewer = catalog
    response = admin_client.post(
        reverse("admin:catalog_compatibility_add"),
        {
            "part": part.pk,
            "machine_model": machine.pk,
            "source": source.pk,
            "reviewer": reviewer.pk,
            "evidence": "Демо: лист 5",
            "status": "VERIFIED",
            "_save": "1",
        },
    )
    assert response.status_code == 302
    assert compatibility_for(part=part, machine_model=machine) == "VERIFIED"
