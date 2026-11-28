from uuid import uuid4

import pytest
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import (
    CatalogSource,
    Category,
    Compatibility,
    MachineModel,
    Manufacturer,
    Part,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def models_of_tractor():
    brand = Manufacturer.objects.create(name="Демо: производитель")
    return tuple(
        MachineModel.objects.create(manufacturer=brand, name=name, machine_type="Демо: трактор")
        for name in ("Демо: Т-1", "Демо: Т-2")
    )


@pytest.fixture
def account():
    return User.objects.create_user(email="fleet-owner@example.test")


def test_private_dashboard_is_available_after_login(client, account):
    client.force_login(account)
    response = client.get("/account/")

    assert response.status_code == 200
    assert "В парке пока нет машин" in response.content.decode()
    assert response.headers["Cache-Control"] == "private, no-store"


@pytest.mark.parametrize("method", ["get", "post"])
def test_anonymous_cannot_open_fleet_forms(client, method):
    for url in ("/account/", "/account/fleet/add/", f"/account/fleet/{uuid4()}/edit/"):
        response = getattr(client, method)(url)
        if method == "post" and url == "/account/":
            assert response.status_code == 405
        else:
            assert response.status_code == 302
            assert response.url.startswith("/account/login/?next=")


def test_create_rejects_unknown_model_and_ignores_forged_owner(client, account, models_of_tractor):
    from apps.accounts.models import MachineInstance

    client.force_login(account)
    other = User.objects.create_user(email="other@example.test")
    url = reverse("accounts:fleet-add")
    response = client.post(url, {"machine_model": "999999", "name": "Демо: не сохранится"})
    assert response.status_code == 200
    assert response.context["form"].errors["machine_model"]
    assert not MachineInstance.objects.exists()

    response = client.post(
        url,
        {"machine_model": models_of_tractor[0].pk, "name": "Демо: моя машина", "owner": other.pk},
    )

    assert response.url == "/account/"
    machine = MachineInstance.objects.get()
    assert machine.owner == account
    assert machine.machine_model == models_of_tractor[0]
    assert machine.serial == ""
    assert "Демо: моя машина" in client.get("/account/").content.decode()


def test_edit_own_machine_preserves_owner(client, account, models_of_tractor):
    from apps.accounts.models import MachineInstance

    first, second = models_of_tractor
    owner = account
    other = User.objects.create_user(email="other@example.test")
    machine = MachineInstance.objects.create(owner=owner, machine_model=first, serial="00100")
    client.force_login(owner)
    url = reverse("accounts:fleet-edit", args=[machine.pk])
    assert client.get(url).context["form"].initial["serial"] == "00100"
    response = client.post(
        url,
        {
            "machine_model": second.pk,
            "name": "Демо: новая модель",
            "serial": "А-907",
            "owner": other.pk,
        },
    )

    assert response.url == "/account/"
    machine.refresh_from_db()
    assert machine.owner == owner
    assert machine.machine_model == second
    assert machine.serial == "А-907"
    assert "А-907" in client.get("/account/").content.decode()


def test_other_account_cannot_read_edit_or_use_foreign_machine(
    client, account, admin_user, models_of_tractor
):
    from apps.accounts.models import MachineInstance

    model, second = models_of_tractor
    foreign = MachineInstance.objects.create(
        owner=account, machine_model=model, name="Демо: чужая машина", serial="SECRET-901"
    )
    own = MachineInstance.objects.create(
        owner=admin_user, machine_model=second, name="Демо: своя машина"
    )
    client.force_login(admin_user)
    listing = client.get("/account/").content.decode()
    assert own.name in listing
    assert foreign.name not in listing and foreign.serial not in listing

    url = reverse("accounts:fleet-edit", args=[foreign.pk])
    get_foreign = client.get(url)
    assert get_foreign.status_code == 404
    assert get_foreign.content == client.get(reverse("accounts:fleet-edit", args=[uuid4()])).content
    assert client.post(url, {"machine_model": second.pk, "serial": "CHANGED"}).status_code == 404
    assert client.get(reverse("accounts:fleet-catalog", args=[foreign.pk])).status_code == 404
    assert client.get(reverse("accounts:fleet-part", args=[foreign.pk, uuid4()])).status_code == 404
    foreign.refresh_from_db()
    assert foreign.owner == account and foreign.serial == "SECRET-901"


def test_private_catalog_uses_saved_model_and_serial_without_copying_it_to_links(
    client, account, admin_user, models_of_tractor
):
    from apps.accounts.models import MachineInstance

    model, second = models_of_tractor
    machine = MachineInstance.objects.create(owner=account, machine_model=model, serial="0010007")
    category = Category.objects.create(name="Демо: фильтры", slug="demo-filters")
    source = CatalogSource.objects.create(title="Демо: паспорт", reference="Демо: выпуск 1")

    def publish(article, name):
        return Part.objects.create(
            category=category,
            manufacturer=model.manufacturer,
            name=name,
            part_no=article,
            source="Демо: база",
            publication_state=Part.PublicationState.PUBLISHED,
        )

    allowed = publish("F-01", "Демо: совместимый")
    blocked = publish("F-02", "Демо: несовместимый")
    for part, status in ((allowed, "VERIFIED"), (blocked, "INCOMPATIBLE")):
        Compatibility.objects.create(
            part=part,
            machine_model=model,
            status=status,
            serial_from=10000,
            serial_to=10099,
            reviewer=admin_user,
            source=source,
            evidence="Демо: таблица",
        )
    client.force_login(account)

    url = reverse("accounts:fleet-catalog", args=[machine.pk])
    response = client.get(url, {"machine": second.pk})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert {row.pk: row.compatibility_status for row in response.context["page_obj"]} == {
        allowed.pk: "VERIFIED"
    }
    detail = reverse("accounts:fleet-part", args=[machine.pk, allowed.pk])
    assert f'href="{detail}"' in response.content.decode()
    assert machine.serial not in response.content.decode()

    card = client.get(detail)
    assert card.context["decision"] == "VERIFIED"
    assert card.headers["Cache-Control"] == "private, no-store"
    assert machine.serial not in card.content.decode()

    public = client.get("/catalog/", {"machine": model.pk})
    assert {row.pk: row.compatibility_status for row in public.context["page_obj"]} == {
        allowed.pk: "UNKNOWN",
        blocked.pk: "UNKNOWN",
    }
    assert machine.serial not in public.content.decode()
