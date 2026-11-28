from uuid import uuid4

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse

from apps.accounts.models import Membership, Organization, User

pytestmark = pytest.mark.django_db


def test_provider_dashboard_requires_login(client):
    response = client.get("/account/providers/")
    assert response.status_code == 302
    assert response.url.startswith("/account/login/?next=")


@pytest.fixture
def seller():
    user = User.objects.create_user(email="demo-seller@example.test")
    organization = Organization.objects.create(
        legal_name="Демо: продавец",
        kind=Organization.Kind.SELLER,
        region="Демо",
        status=Organization.Status.VERIFIED,
    )
    Membership.objects.create(
        user=user,
        organization=organization,
        role=Membership.Role.SELLER,
        status=Membership.Status.ACTIVE,
    )
    return user, organization


@pytest.fixture
def workshop(seller):
    user, organization = seller
    Membership.objects.create(
        user=user,
        organization=organization,
        role=Membership.Role.WORKSHOP,
        status=Membership.Status.ACTIVE,
    )
    return user, organization


def profile_url(organization, kind):
    return reverse("marketplace:profile-edit", args=[organization.pk, kind])


def profile_data(name="Демо: профиль"):
    return {"display_name": name, "location": "Демо: город", "contacts": "demo@example.test"}


def make_profile(workshop, kind="workshop"):
    from apps.marketplace.models import ProviderProfile

    return ProviderProfile.objects.create(organization=workshop[1], kind=kind, **profile_data())


def moderate(admin_client, obj, status, **fields):
    return admin_client.post(
        reverse(f"admin:marketplace_{obj._meta.model_name}_change", args=[obj.pk]),
        {"status": status, "review_revision": obj.revision, "_save": "1", **fields},
    )


def test_profile_roles_and_org_scope_cannot_be_overridden(client, seller, admin_user):
    from apps.marketplace.models import ProviderProfile

    owner, organization = seller
    stranger_org = Organization.objects.create(
        legal_name="Демо: чужая", kind="seller", region="Демо"
    )
    client.force_login(owner)
    assert client.get(profile_url(organization, "workshop")).status_code == 404
    assert client.post(profile_url(stranger_org, "seller"), profile_data()).status_code == 404
    response = client.post(
        profile_url(organization, "seller"),
        profile_data()
        | {"organization": stranger_org.pk, "kind": "workshop", "status": "verified"},
    )
    assert response.status_code == 302
    profile = ProviderProfile.objects.get()
    assert (profile.organization, profile.kind, profile.status) == (organization, "seller", "draft")

    client.force_login(admin_user)
    assert client.get(profile_url(organization, "seller")).status_code == 404
    assert client.get("/account/providers/").headers["Cache-Control"] == "private, no-store"


def test_approval_and_live_membership_are_required_to_publish(client, admin_client, seller):
    from apps.marketplace.permissions import publishable_profiles_for

    owner, organization = seller
    profile = make_profile(seller, "seller")
    client.force_login(owner)
    submit = reverse("marketplace:profile-submit", args=[organization.pk, "seller"])
    public = reverse("marketplace:seller-detail", args=[profile.pk])
    assert not publishable_profiles_for(owner, "seller").exists()
    assert client.get(public).status_code == 404
    assert client.get(submit).status_code == 405
    assert client.post(submit).status_code == 302
    profile.refresh_from_db()
    assert profile.status == "pending"
    assert client.get(public).status_code == 404

    assert moderate(admin_client, profile, "verified").status_code == 302
    profile.refresh_from_db()
    assert profile.reviewed_by_id and profile.reviewed_at
    assert client.get(public).status_code == 200
    assert publishable_profiles_for(owner, "seller").get() == profile
    organization.status = Organization.Status.PENDING
    organization.save(update_fields=["status"])
    assert client.get(public).status_code == 404
    assert not publishable_profiles_for(owner, "seller").exists()

    organization.status = Organization.Status.VERIFIED
    organization.save(update_fields=["status"])
    Membership.objects.filter(user=owner, organization=organization).update(status="revoked")
    assert not publishable_profiles_for(owner, "seller").exists()
    assert client.get(profile_url(organization, "seller")).status_code == 404
    assert client.get(public).status_code == 200


def test_edit_invalidates_approval_and_stale_review_cannot_approve_new_revision(
    client, admin_client, workshop
):
    owner, organization = workshop
    profile = make_profile(workshop)
    client.force_login(owner)
    submit = reverse("marketplace:profile-submit", args=[organization.pk, "workshop"])
    assert client.post(submit).status_code == 302
    profile.refresh_from_db()
    assert moderate(admin_client, profile, "verified").status_code == 302
    public = reverse("marketplace:workshop-detail", args=[profile.pk])
    assert client.get(public).status_code == 200

    assert (
        client.post(
            profile_url(organization, "workshop"), profile_data("Демо: новая версия")
        ).status_code
        == 302
    )
    assert client.get(public).status_code == 404
    assert client.post(submit).status_code == 302
    response = moderate(admin_client, profile, "verified")
    assert response.status_code == 200
    assert "Данные изменились" in response.content.decode()
    profile.refresh_from_db()
    assert profile.status == "pending"


def test_rejection_requires_reason_and_reason_is_only_in_owner_cabinet(
    client, admin_client, workshop
):
    profile = make_profile(workshop)
    client.force_login(workshop[0])
    client.post(reverse("marketplace:profile-submit", args=[workshop[1].pk, "workshop"]))
    profile.refresh_from_db()
    assert moderate(admin_client, profile, "rejected").status_code == 200
    assert (
        moderate(
            admin_client, profile, "rejected", review_note="Демо: повторная проверка"
        ).status_code
        == 302
    )
    assert "повторная проверка" in client.get(profile_url(workshop[1], "workshop")).content.decode()
    assert client.get(reverse("marketplace:workshop-detail", args=[profile.pk])).status_code == 404


def test_equipment_measurements_are_validated_and_private_proof_is_not_public(
    client, admin_client, workshop
):
    from apps.marketplace.models import Equipment

    owner, organization = workshop
    profile = make_profile(workshop)
    client.force_login(owner)
    client.post(reverse("marketplace:profile-submit", args=[organization.pk, "workshop"]))
    profile.refresh_from_db()
    assert moderate(admin_client, profile, "verified").status_code == 302

    url = reverse("marketplace:equipment-add", args=[organization.pk])
    data = {
        "name": "Демо: оборудование",
        "technology": "milling",
        "material": "Демо: алюминий",
        "max_x_mm": "500",
        "max_y_mm": "250",
        "max_z_mm": "100",
        "tolerance_mm": "0.01",
        "proof_reference": "Демо: внутренний документ",
    }
    assert client.post(url, data | {"max_y_mm": ""}).status_code == 200
    assert client.post(url, data | {"tolerance_mm": "0"}).status_code == 200
    assert not Equipment.objects.exists()
    assert client.post(url, data).status_code == 302
    equipment = Equipment.objects.get()
    public = reverse("marketplace:workshop-detail", args=[profile.pk])
    assert equipment.name not in client.get(public).content.decode()
    client.post(reverse("marketplace:equipment-submit", args=[organization.pk, equipment.pk]))
    html = client.get(public).content.decode()
    assert "Заявлено, не подтверждено" in html and equipment.name in html
    assert equipment.proof_reference not in html

    equipment.refresh_from_db()
    assert moderate(admin_client, equipment, "verified").status_code == 302
    assert "Возможность подтверждена" in client.get(public).content.decode()
    assert (
        client.post(
            reverse("marketplace:equipment-edit", args=[organization.pk, equipment.pk]),
            data | {"max_x_mm": "600"},
        ).status_code
        == 302
    )
    assert equipment.name not in client.get(public).content.decode()


def test_foreign_equipment_uuid_and_revocation_do_not_allow_owner_operations(client, workshop):
    from apps.marketplace.models import Equipment

    profile = make_profile(workshop)
    owner, organization = workshop
    equipment = Equipment.objects.create(
        profile=profile, name="Демо: оборудование", technology="cutting", material="Демо: металл"
    )
    client.force_login(owner)
    assert (
        client.get(
            reverse("marketplace:equipment-edit", args=[organization.pk, uuid4()])
        ).status_code
        == 404
    )
    Membership.objects.filter(user=owner, organization=organization, role="workshop").update(
        status="revoked"
    )
    edit = reverse("marketplace:equipment-edit", args=[organization.pk, equipment.pk])
    assert client.get(edit).status_code == 404
    assert client.post(edit, {"name": "Демо: подмена"}).status_code == 404


def test_admin_requires_explicit_moderation_permission(client, workshop):
    profile = make_profile(workshop)
    owner, organization = workshop
    client.force_login(owner)
    client.post(reverse("marketplace:profile-submit", args=[organization.pk, "workshop"]))
    profile.refresh_from_db()

    staff = User.objects.create_user(email="demo-staff@example.test", is_staff=True)
    staff.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="marketplace", codename="change_providerprofile"
        )
    )
    client.force_login(staff)
    assert moderate(client, profile, "verified").status_code == 403
    profile.refresh_from_db()
    assert profile.status == "pending"

    staff.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="marketplace", codename="moderate_providerprofile"
        )
    )
    assert moderate(client, profile, "verified").status_code == 302
    profile.refresh_from_db()
    assert profile.reviewed_by == staff


def test_dedicated_moderator_can_view_queue_and_review_result(client, workshop):
    profile = make_profile(workshop)
    owner, organization = workshop
    client.force_login(owner)
    client.post(reverse("marketplace:profile-submit", args=[organization.pk, "workshop"]))
    profile.refresh_from_db()

    moderator = User.objects.create_user(email="demo-reviewer@example.test", is_staff=True)
    moderator.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="marketplace", codename="moderate_providerprofile"
        )
    )
    client.force_login(moderator)
    queue = reverse("admin:marketplace_providerprofile_changelist")
    change = reverse("admin:marketplace_providerprofile_change", args=[profile.pk])
    assert queue in client.get(reverse("admin:index")).content.decode()
    assert client.get(queue).status_code == 200
    assert client.get(change).status_code == 200
    assert moderate(client, profile, "verified").status_code == 302
    assert client.get(change).status_code == 200
    assert moderate(client, profile, "rejected", review_note="Демо").status_code == 403
