import pytest
from django.urls import reverse
from test_provider_profiles import make_profile, moderate, seller, workshop
from test_public_catalog import context, make_part

from apps.accounts.models import Membership

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("seller", "workshop", "context")]
__all__ = ["context", "seller", "workshop"]


@pytest.fixture
def part(context):
    return make_part(context, "E108", "Демо: деталь E1-08")


@pytest.fixture
def product_data(part):
    return {
        "part": part.pk,
        "seller_sku": "  000A  ",
        "price_rubles": "10,05",
        "stock": "0",
        "lead_time_days": "2",
        "description": "<b>Демо</b>",
    }


def offer_url(kind, action, *args):
    return reverse(f"marketplace:{kind}-{action}", args=args)


def test_product_draft_publish_and_unpublish(client, admin_client, seller, part, product_data):
    profile = make_profile(seller, "seller")
    profile.status = "pending"
    profile.save(update_fields=["status"])
    assert moderate(admin_client, profile, "verified").status_code == 302
    client.force_login(seller[0])
    create = offer_url("product", "create")
    assert (
        client.post(create, product_data | {"profile": profile.pk, "active": "1"}).status_code
        == 302
    )

    from apps.marketplace.models import ProductOffer

    offer = ProductOffer.objects.get()
    assert (offer.seller_sku, offer.price_minor, offer.active) == ("000A", 1005, False)
    public = reverse("catalog:detail", args=[part.pk])
    publish = offer_url("product", "publish", offer.pk)
    assert client.get(publish).status_code == 405
    assert client.post(publish).status_code == 302
    body = client.get(public).content.decode()
    assert "10,05" in body and "Нет в наличии" in body
    assert "&lt;b&gt;Демо&lt;/b&gt;" in body
    assert client.post(offer_url("product", "unpublish", offer.pk)).status_code == 302
    assert "10,05" not in client.get(public).content.decode()


def test_unapproved_profile_cannot_publish_and_revoked_member_cannot_edit(
    client, seller, product_data
):
    profile = make_profile(seller, "seller")
    client.force_login(seller[0])
    create = offer_url("product", "create")
    assert client.post(create, product_data | {"profile": profile.pk}).status_code == 302

    from apps.marketplace.models import ProductOffer

    offer = ProductOffer.objects.get()
    response = client.post(offer_url("product", "publish", offer.pk), follow=True)
    assert "Для публикации нужны подтверждённый профиль и организация." in response.content.decode()
    offer.refresh_from_db()
    assert not offer.active

    Membership.objects.filter(user=seller[0], role="seller").update(status="revoked")
    assert client.post(offer_url("product", "edit", offer.pk), product_data).status_code == 404


@pytest.fixture
def approved_profile(admin_client):
    def approve(provider, kind, name="Демо: профиль"):
        profile = make_profile(provider, kind)
        profile.status = "pending"
        profile.display_name = name
        profile.save(update_fields=["status", "display_name"])
        assert moderate(admin_client, profile, "verified").status_code == 302
        profile.refresh_from_db()
        return profile

    return approve


def another_seller():
    from apps.accounts.models import Organization, User

    user = User.objects.create_user(email="demo-other-seller@example.test")
    org = Organization.objects.create(
        legal_name="Демо: другой поставщик", kind="seller", region="Демо", status="verified"
    )
    Membership.objects.create(user=user, organization=org, role="seller", status="active")
    return user, org


def test_product_scope_duplicate_and_hidden_part(client, seller, part, product_data, context):
    from apps.marketplace.models import ProductOffer

    profile = make_profile(seller, "seller")
    other = another_seller()
    other_profile = make_profile(other, "seller")
    hidden = make_part(context, "E108-DRAFT", "Демо: скрытая")
    hidden.publication_state = "DRAFT"
    hidden.save(update_fields=["publication_state"])
    create = offer_url("product", "create")
    assert client.post(create, product_data).status_code == 302
    client.force_login(seller[0])
    assert client.get(offer_url("service", "create")).status_code == 404
    assert (
        "profile"
        in client.post(create, product_data | {"profile": other_profile.pk}).context["form"].errors
    )
    assert (
        "part"
        in client.post(create, product_data | {"profile": profile.pk, "part": hidden.pk})
        .context["form"]
        .errors
    )
    assert client.post(create, product_data | {"profile": profile.pk}).status_code == 302
    response = client.post(create, product_data | {"profile": profile.pk, "seller_sku": "000A"})
    assert "seller_sku" in response.context["form"].errors
    assert (
        client.post(
            create, product_data | {"profile": profile.pk, "seller_sku": "000a"}
        ).status_code
        == 302
    )

    offer = ProductOffer.objects.get(seller_sku="000A")
    edit = offer_url("product", "edit", offer.pk)
    assert (
        client.post(
            edit,
            product_data
            | {"profile": other_profile.pk, "currency": "USD", "blocked": "1", "stock": "7"},
        ).status_code
        == 302
    )
    offer.refresh_from_db()
    assert (offer.profile, offer.currency, offer.blocked, offer.stock) == (profile, "RUB", False, 7)

    client.force_login(other[0])
    assert client.post(create, product_data | {"profile": other_profile.pk}).status_code == 302
    for action in ("edit", "publish", "unpublish"):
        assert client.post(offer_url("product", action, offer.pk), product_data).status_code == 404

    Membership.objects.create(user=seller[0], organization=other[1], role="seller", status="active")
    client.force_login(seller[0])
    page = client.get(offer_url("product", "list")).context["page_obj"]
    assert {item.profile_id for item in page} == {profile.pk, other_profile.pk}
    part.publication_state = "DRAFT"
    part.save(update_fields=["publication_state"])
    assert client.post(edit, product_data).status_code == 302


def test_product_visibility_is_live_sorted_and_bounded(
    client, seller, part, approved_profile, django_assert_num_queries
):
    from apps.marketplace.models import ProductOffer
    from apps.marketplace.offer_selectors import public_products

    first = approved_profile(seller, "seller", "Демо: первый продавец")
    second = approved_profile(another_seller(), "seller", "Демо: второй продавец")
    for profile, price in ((first, 5600), (second, 1000)):
        ProductOffer.objects.create(
            profile=profile,
            part=part,
            seller_sku="SKU",
            price_minor=price,
            stock=1,
            lead_time_days=4,
            active=True,
            description=profile.display_name,
        )
    ProductOffer.objects.create(
        profile=first,
        part=part,
        seller_sku="BLOCKED",
        price_minor=1,
        stock=1,
        lead_time_days=1,
        active=True,
        blocked=True,
        block_reason="Не публиковать",
        description="Демо: блокировка",
    )
    ProductOffer.objects.create(
        profile=first,
        part=part,
        seller_sku="INACTIVE",
        price_minor=1,
        stock=1,
        lead_time_days=1,
        description="Демо: черновик",
    )
    url = reverse("catalog:detail", args=[part.pk])
    body = client.get(url).content.decode()
    assert body.index("10,00") < body.index("56,00")
    assert "В наличии: 1 шт." in body and 'Обновлено: <time datetime="' in body
    assert "Демо: блокировка" not in body and "Демо: черновик" not in body
    assert "Не публиковать" not in body
    with django_assert_num_queries(1):
        assert [(o.profile.display_name, o.part.name) for o in public_products()] == [
            (second.display_name, part.name),
            (first.display_name, part.name),
        ]

    seller_url = reverse("marketplace:seller-detail", args=[first.pk])
    seller_body = client.get(seller_url).content.decode()
    assert "56,00" in seller_body and url in seller_body and "10,00" not in seller_body
    organization = first.organization
    organization.status = "suspended"
    organization.save(update_fields=["status"])
    assert "56,00" not in client.get(url).content.decode()
    assert client.get(seller_url).status_code == 404
    client.force_login(seller[0])
    offer = ProductOffer.objects.get(profile=first, seller_sku="SKU")
    assert client.post(offer_url("product", "unpublish", offer.pk)).status_code == 302
    organization.status = "verified"
    organization.save(update_fields=["status"])
    assert "56,00" not in client.get(url).content.decode()

    part.publication_state = "ARCHIVED"
    part.save(update_fields=["publication_state"])
    assert client.get(url).status_code == 404
    second_url = reverse("marketplace:seller-detail", args=[second.pk])
    assert "Нет опубликованных товарных предложений." in client.get(second_url).content.decode()


@pytest.fixture
def service_data():
    return {
        "title": "  Демо: ремонт  ",
        "technology": "repair",
        "pricing_type": "HOURLY",
        "price_rubles": "2500.50",
        "lead_time_days": "",
        "material": "Сталь",
        "limitations": "До <5 кг",
    }


def test_service_edit_tariffs_and_live_eligibility(
    client, workshop, approved_profile, service_data
):
    from apps.marketplace.models import ServiceOffer

    profile = approved_profile(workshop, "workshop")
    client.force_login(workshop[0])
    create = offer_url("service", "create")
    assert client.post(create, service_data | {"profile": profile.pk}).status_code == 302
    offer = ServiceOffer.objects.get()
    assert (offer.title, offer.price_minor, offer.lead_time_days) == ("Демо: ремонт", 250050, None)
    publish = offer_url("service", "publish", offer.pk)
    assert client.get(offer_url("service", "list")).status_code == 200
    profile.organization.status = "pending"
    profile.organization.save(update_fields=["status"])
    assert client.post(publish).status_code == 302
    offer.refresh_from_db()
    assert not offer.active
    profile.organization.status = "verified"
    profile.organization.save(update_fields=["status"])
    client.post(publish)

    public = reverse("marketplace:workshop-detail", args=[profile.pk])
    body = client.get(public).content.decode()
    assert "2500,50 ₽ / час" in body and "Срок исполнения: не указан" in body
    assert "До &lt;5 кг" in body and "Сталь" in body
    edit = offer_url("service", "edit", offer.pk)
    for tariff, expected in (("FIXED", "2500,50 ₽ / услуга"), ("FROM", "От 2500,50 ₽ / услуга")):
        assert client.post(edit, service_data | {"pricing_type": tariff}).status_code == 302
        assert expected in client.get(public).content.decode()
    assert client.post(edit, service_data | {"pricing_type": "ON_REQUEST"}).status_code == 302
    assert "Цена по запросу" in client.get(public).content.decode()
    offer.refresh_from_db()
    assert offer.price_minor is None and offer.active
    assert client.post(offer_url("service", "unpublish", offer.pk)).status_code == 302
    assert "Нет опубликованных услуг." in client.get(public).content.decode()


def test_moderation_permission_and_block_persist_across_owner_edits(
    client, admin_client, seller, approved_profile, part, product_data
):
    from django.contrib.auth.models import Permission
    from django.test import Client

    from apps.marketplace.models import ProductOffer

    profile = approved_profile(seller, "seller")
    client.force_login(seller[0])
    client.post(offer_url("product", "create"), product_data | {"profile": profile.pk})
    offer = ProductOffer.objects.get()
    publish = offer_url("product", "publish", offer.pk)
    client.post(publish)
    url = reverse("admin:marketplace_productoffer_change", args=[offer.pk])
    user = seller[0]
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    user.user_permissions.add(Permission.objects.get(codename="change_productoffer"))
    decision = {"blocked": "on", "block_reason": "Демо: причина", "_save": "1"}
    assert client.post(url, decision).status_code == 403

    assert admin_client.post(url, decision | {"block_reason": ""}).status_code == 200
    assert admin_client.get(reverse("admin:marketplace_productoffer_add")).status_code == 403
    assert (
        admin_client.post(
            url, decision | {"active": "", "price_minor": "1", "profile": "invalid"}
        ).status_code
        == 302
    )
    response = admin_client.post(url, decision | {"block_reason": "   "})
    assert response.status_code == 200
    assert "block_reason" in response.context["adminform"].form.errors
    offer.refresh_from_db()
    assert offer.blocked and offer.block_reason == "Демо: причина"

    edit = offer_url("product", "edit", offer.pk)
    assert client.post(edit, product_data | {"blocked": "", "block_reason": ""}).status_code == 302
    client.post(offer_url("product", "unpublish", offer.pk))
    client.post(publish)
    offer.refresh_from_db()
    assert (offer.active, offer.blocked, offer.block_reason, offer.price_minor) == (
        False,
        True,
        "Демо: причина",
        1005,
    )
    seller_url = reverse("marketplace:seller-detail", args=[profile.pk])
    assert "Демо: причина" not in client.get(seller_url).content.decode()
    assert "Нет опубликованных товарных предложений." in client.get(seller_url).content.decode()
    assert "10,05" not in client.get(reverse("catalog:detail", args=[part.pk])).content.decode()

    assert admin_client.post(url, {"block_reason": "Демо: снятие", "_save": "1"}).status_code == 302
    secure_client = Client(enforce_csrf_checks=True)
    secure_client.force_login(user)
    assert secure_client.post(publish).status_code == 403
    assert secure_client.post(edit, product_data).status_code == 403
    client.post(publish)
    offer.refresh_from_db()
    assert offer.active and not offer.blocked and offer.reviewed_by_id


@pytest.mark.parametrize(
    ("raw", "expected"), [("0", 0), ("00001,02", 102), ("1.1", 110), ("21474836.47", 2147483647)]
)
def test_exact_conversion(raw, expected):
    from apps.marketplace.offer_services import rubles_to_minor

    assert rubles_to_minor(raw) == expected


@pytest.mark.parametrize("raw", ["-1", "NaN", "Infinity", "1.001", "1.230", "1e1", "21474836.48"])
def test_invalid_price(raw):
    from django.core.exceptions import ValidationError

    from apps.marketplace.offer_services import rubles_to_minor

    with pytest.raises(ValidationError):
        rubles_to_minor(raw)


@pytest.mark.parametrize(
    "invalid",
    [
        {"seller_sku": "  "},
        {"price_minor": -1},
        {"price_minor": 2147483648},
        {"currency": "USD"},
        {"stock": -1},
        {"lead_time_days": -1},
        {"blocked": True},
    ],
)
def test_product_database_constraints(seller, part, invalid):
    from django.db import DataError, IntegrityError, transaction

    from apps.marketplace.models import ProductOffer

    profile = make_profile(seller, "seller")
    data = dict(
        profile=profile, part=part, seller_sku="SKU", price_minor=1, stock=1, lead_time_days=0
    )
    with pytest.raises((IntegrityError, DataError)), transaction.atomic():
        ProductOffer.objects.create(**(data | invalid))
    assert not ProductOffer.objects.exists()


@pytest.mark.parametrize(
    "invalid",
    [
        {"pricing_type": "WRONG"},
        {"pricing_type": "ON_REQUEST"},
        {"price_minor": None},
        {"technology": "unknown"},
        {"lead_time_days": -1},
        {"title": "  "},
    ],
)
def test_service_database_constraints(workshop, invalid):
    from django.db import IntegrityError, transaction

    from apps.marketplace.models import ServiceOffer

    profile = make_profile(workshop)
    data = dict(
        profile=profile,
        title="Демо: услуга",
        technology="repair",
        pricing_type="FIXED",
        price_minor=1,
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        ServiceOffer.objects.create(**(data | invalid))
    assert not ServiceOffer.objects.exists()


def test_product_profile_invariants_and_immutable_organization(workshop, part):
    from django.core.exceptions import ValidationError
    from django.db import IntegrityError, transaction

    from apps.marketplace.models import ProductOffer, ProviderProfile

    profile = make_profile(workshop)
    offer = ProductOffer(
        profile=profile, part=part, seller_sku="SKU", price_minor=1, stock=1, lead_time_days=0
    )
    with pytest.raises(ValidationError, match="Тип профиля"):
        offer.clean()

    profile = make_profile(workshop, "seller")
    offer.profile = profile
    part.publication_state = "DRAFT"
    part.save(update_fields=["publication_state"])
    with pytest.raises(ValidationError, match="Выберите опубликованную деталь"):
        offer.clean()

    with pytest.raises(IntegrityError), transaction.atomic():
        ProviderProfile.objects.filter(pk=profile.pk).update(organization=another_seller()[1])


@pytest.mark.django_db(transaction=True)
def test_concurrent_duplicate_returns_form_error(seller, product_data):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections
    from django.test import Client

    from apps.marketplace.models import ProductOffer

    profile = make_profile(seller, "seller")
    ready = Barrier(2)

    def submit():
        client = Client()
        try:
            client.force_login(seller[0])
            ready.wait(timeout=10)
            response = client.post(
                offer_url("product", "create"), product_data | {"profile": profile.pk}
            )
            if response.status_code == 200:
                assert "seller_sku" in response.context["form"].errors
            return response.status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        submits = [pool.submit(submit) for _ in range(2)]
        assert sorted(result.result(timeout=20) for result in submits) == [200, 302]
    assert ProductOffer.objects.count() == 1
