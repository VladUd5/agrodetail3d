from decimal import Decimal
from uuid import uuid4

import pytest

from apps.catalog.models import (
    AttributeDefinition,
    CatalogSource,
    Category,
    Compatibility,
    MachineModel,
    Manufacturer,
    Part,
    PartAlias,
    PartAttribute,
    PartRelation,
)

pytestmark = pytest.mark.django_db
CATALOG = "/catalog/"


@pytest.fixture
def context():
    category = Category.objects.create(name="Демо: Насосы", slug="demo-pumps")
    brand = Manufacturer.objects.create(name="Демо: завод")
    machine = MachineModel.objects.create(
        manufacturer=brand, name="Демо: Т-16", machine_type="Демо: трактор"
    )
    source = CatalogSource.objects.create(title="Демо: каталог Т-16", reference="Демо: выпуск 4")
    return category, brand, machine, source


def make_part(context, number, name, **fields):
    category, brand, *_ = context
    return Part.objects.create(
        **{
            "category": category,
            "manufacturer": brand,
            "part_no": number,
            "name": name,
            "publication_state": Part.PublicationState.PUBLISHED,
            "source": "Демо: паспорт",
            **fields,
        }
    )


def path(part):
    return f"/parts/{part.pk}/"


def set_rule(part, context, reviewer, status, **scope):
    _, _, machine, source = context
    return Compatibility.objects.create(
        part=part,
        machine_model=machine,
        status=status,
        source=source,
        reviewer=reviewer,
        evidence="Демо: служебные подробности",
        **scope,
    )


def test_home_links_to_public_catalog(client):
    response = client.get("/")
    assert f'action="{CATALOG}"' in response.content.decode()


def test_empty_catalog_is_explicit(client):
    response = client.get(CATALOG)
    assert response.status_code == 200
    assert "В каталоге пока нет опубликованных деталей" in response.content.decode()


def test_search_normalizes_exact_article_and_ranks_it_before_text_hits(client, context):
    part = make_part(context, "AB‑123", "Демо: фильтр масляный")
    text_hit = make_part(context, "F-01", "Демо: AB-123 фильтр")
    PartAlias.objects.create(
        part=part, kind=PartAlias.Kind.ARTICLE, value="ZX-56", source=context[3]
    )

    response = client.get(CATALOG, {"q": "ab-123"})
    assert response.status_code == 200
    assert list(response.context["page_obj"]) == [part, text_hit]
    for query in ("AB 123", "zx ‑ 56"):
        assert list(client.get(CATALOG, {"q": query}).context["page_obj"]) == [part]


def test_text_search_uses_name_synonym_and_parameter(client, context):
    part = make_part(context, "F-01", "Демо: кожух")
    PartAlias.objects.create(
        part=part, kind=PartAlias.Kind.SYNONYM, value="Крышка резервная", source=context[3]
    )
    material = AttributeDefinition.objects.create(
        category=context[0], key="material", name="Материал", data_type="text"
    )
    PartAttribute.objects.create(part=part, definition=material, text_value="Алюминий")

    for query in ("КОЖУХ", "крышка   резервная", "алюминий"):
        assert list(client.get(CATALOG, {"q": query}).context["page_obj"]) == [part]


def test_draft_archived_and_uuid_of_missing_part_are_not_public(client, context):
    visible = make_part(context, "P-10", "Демо: публичная деталь")
    for state in (Part.PublicationState.DRAFT, Part.PublicationState.ARCHIVED):
        hidden = make_part(context, f"P-{state}", f"Демо: {state}", publication_state=state)
        assert client.get(path(hidden)).status_code == 404
    assert client.get(f"/parts/{uuid4()}/").status_code == 404
    assert list(client.get(CATALOG).context["page_obj"]) == [visible]


def test_machine_filter_hides_model_wide_conflict_and_marks_uncertainty(
    client, context, admin_user
):
    yes = make_part(context, "P-01", "Демо: подходит")
    no = make_part(context, "P-02", "Демо: не подходит")
    unknown = make_part(context, "P-03", "Демо: неизвестно")
    set_rule(yes, context, admin_user, "VERIFIED")
    set_rule(no, context, admin_user, "INCOMPATIBLE")
    set_rule(no, context, admin_user, "VERIFIED", serial_from=100, serial_to=199)
    set_rule(unknown, context, admin_user, "VERIFIED")
    set_rule(unknown, context, admin_user, "INCOMPATIBLE", serial_from=100, serial_to=199)

    response = client.get(CATALOG, {"machine": context[2].pk})
    assert {part.pk: part.compatibility_status for part in response.context["page_obj"]} == {
        yes.pk: "VERIFIED",
        unknown.pk: "UNKNOWN",
    }
    html = response.content.decode()
    assert "Совместимость подтверждена" in html
    assert "Совместимость не установлена" in html
    assert no.name not in html

    detail = client.get(path(no), {"machine": context[2].pk})
    assert detail.status_code == 200
    assert "Несовместима" in detail.content.decode()


def test_filters_by_category_branch_manufacturer_type_and_canonical_range(
    client, context, admin_user
):
    parent, brand, machine, _ = context
    child = Category.objects.create(name="Демо: Гидронасосы", slug="demo-hydraulic", parent=parent)
    dimension = AttributeDefinition.objects.create(
        category=child, key="diameter", name="Диаметр", data_type="number", unit="mm"
    )
    match = make_part(context, "P-01", "Демо: в диапазоне", category=child)
    large = make_part(context, "P-02", "Демо: слишком большой", category=child)
    unknown = make_part(context, "P-03", "Демо: нет связи", category=child)
    for part, size in ((match, Decimal("2.54")), (large, Decimal("4")), (unknown, Decimal("2.5"))):
        PartAttribute.objects.create(
            part=part, definition=dimension, source_numeric_value=size, source_unit="cm"
        )
    for part in (match, large):
        set_rule(part, context, admin_user, "UNKNOWN")

    response = client.get(
        CATALOG,
        {
            "category": parent.pk,
            "manufacturer": brand.pk,
            "machine_type": machine.machine_type,
            "parameter": dimension.pk,
            "min_value": "25",
            "max_value": "26",
        },
    )
    assert list(response.context["page_obj"]) == [match]


def test_detail_exposes_data_but_not_private_evidence_or_hidden_analogs(
    client, context, admin_user
):
    part = make_part(context, "F-01", "Демо: кожух")
    related = make_part(context, "F-02", "Демо: видимый аналог")
    hidden = make_part(
        context, "F-03", "Демо: черновой аналог", publication_state=Part.PublicationState.DRAFT
    )
    for target in (related, hidden):
        PartRelation.objects.create(
            source_part=part,
            target_part=target,
            kind="ANALOGUE",
            source=context[3],
            verified=True,
            evidence="Демо: обоснование",
        )
    set_rule(part, context, admin_user, "VERIFIED")
    PartAlias.objects.create(part=part, kind="ARTICLE", value="ALT-01", source=context[3])

    html = client.get(path(part)).content.decode()
    assert all(value in html for value in (part.name, context[3].title, related.name, "ALT-01"))
    assert hidden.name not in html
    assert "Демо: служебные подробности" not in html
    assert admin_user.email not in html


def test_pagination_keeps_filters(client, context):
    for number in range(25):
        make_part(context, f"P-{number:02}", f"Демо: фильтр {number:02}")
    first = client.get(CATALOG, {"q": "фильтр", "manufacturer": context[1].pk})
    second = client.get(CATALOG, {"q": "фильтр", "manufacturer": context[1].pk, "page": 2})

    assert len(first.context["page_obj"]) == 20
    assert len(second.context["page_obj"]) == 5
    assert "manufacturer=" in first.content.decode() and "page=2" in first.content.decode()
    assert client.get(CATALOG, {"page": 99}).status_code == 404


@pytest.mark.parametrize("query", [{"machine": "bad"}, {"min_value": "2"}, {"q": "а" * 151}])
def test_bad_filters_show_errors_instead_of_unfiltered_results(client, context, query):
    part = make_part(context, "F-01", "Демо: скрыт при невалидном фильтре")
    response = client.get(CATALOG, query)
    assert response.status_code == 400
    assert "Проверьте параметры поиска" in response.content.decode()
    assert part.name not in response.content.decode()


def test_no_matches_has_clear_empty_state(client, context):
    make_part(context, "P-01", "Демо: фильтр")
    assert "Ничего не найдено" in client.get(CATALOG, {"q": "неизвестная позиция"}).content.decode()
