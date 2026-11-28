from uuid import uuid4

import pytest
from django.db import IntegrityError, transaction
from django.urls import reverse

from apps.accounts.models import Membership, Organization, User
from apps.accounts.permissions import organizations_for

pytestmark = pytest.mark.django_db


@pytest.fixture
def organizations():
    first = Organization.objects.create(
        legal_name="Демо: первое хозяйство",
        kind=Organization.Kind.FARM,
        region="Демо: регион А",
    )
    second = Organization.objects.create(
        legal_name="Демо: вторая мастерская",
        kind=Organization.Kind.WORKSHOP,
        region="Демо: регион Б",
    )
    return first, second


def grant(user, organization, role, *, status=Membership.Status.ACTIVE):
    return Membership.objects.create(user=user, organization=organization, role=role, status=status)


def detail_url(organization_id):
    return reverse("accounts:organization-detail", args=[organization_id])


def test_same_user_can_have_different_roles_in_two_organizations(organizations):
    first, second = organizations
    account = User.objects.create_user(email="member@example.test")
    grant(account, first, Membership.Role.CUSTOMER)
    grant(account, second, Membership.Role.WORKSHOP)
    grant(account, first, Membership.Role.WORKSHOP, status=Membership.Status.REVOKED)

    assert set(organizations_for(account)) == {first, second}
    assert list(organizations_for(account, role=Membership.Role.CUSTOMER)) == [first]
    assert list(organizations_for(account, role=Membership.Role.WORKSHOP)) == [second]


def test_active_roles_in_same_organization_do_not_duplicate_the_object(organizations):
    first, _ = organizations
    account = User.objects.create_user(email="member@example.test")
    grant(account, first, Membership.Role.CUSTOMER)
    grant(account, first, Membership.Role.SELLER)

    assert list(organizations_for(account)) == [first]
    with pytest.raises(IntegrityError), transaction.atomic():
        grant(account, first, Membership.Role.SELLER)


def test_two_sellers_only_see_their_own_organizations(client, organizations):
    first, second = organizations
    first_seller = User.objects.create_user(email="seller-a@example.test")
    second_seller = User.objects.create_user(email="seller-b@example.test")
    grant(first_seller, first, Membership.Role.SELLER)
    grant(second_seller, second, Membership.Role.SELLER)

    for seller, own, other in [(first_seller, first, second), (second_seller, second, first)]:
        client.force_login(seller)
        listing = client.get(reverse("accounts:organization-list"))
        assert listing.status_code == 200
        assert listing.headers["Cache-Control"] == "private, no-store"
        assert own.legal_name in listing.content.decode()
        assert other.legal_name not in listing.content.decode()

        detail = client.get(detail_url(own.pk))
        assert detail.status_code == 200
        assert detail.headers["Cache-Control"] == "private, no-store"
        assert own.legal_name in detail.content.decode()
        foreign = client.get(detail_url(other.pk))
        assert foreign.status_code == 404
        assert foreign.headers["Cache-Control"] == "private, no-store"
        assert foreign.content == client.get(detail_url(uuid4())).content


def test_revocation_takes_effect_without_logging_out(client, organizations):
    first, second = organizations
    account = User.objects.create_user(email="member@example.test")
    first_membership = grant(account, first, Membership.Role.SELLER)
    grant(account, second, Membership.Role.CUSTOMER)
    client.force_login(account)
    assert client.get(detail_url(first.pk)).status_code == 200

    first_membership.status = Membership.Status.REVOKED
    first_membership.save(update_fields=["status"])
    assert client.get(detail_url(first.pk)).status_code == 404
    assert client.get(detail_url(second.pk)).status_code == 200
    assert (
        first.legal_name not in client.get(reverse("accounts:organization-list")).content.decode()
    )


def test_invited_member_and_suspended_organization_are_not_accessible(client, organizations):
    first, second = organizations
    second.status = Organization.Status.SUSPENDED
    second.save(update_fields=["status"])
    account = User.objects.create_user(email="member@example.test")
    membership = Membership.objects.create(
        user=account, organization=first, role=Membership.Role.SELLER
    )
    assert membership.status == Membership.Status.INVITED
    grant(account, second, Membership.Role.SELLER)
    client.force_login(account)

    assert not organizations_for(account).exists()
    assert client.get(detail_url(first.pk)).status_code == 404
    assert client.get(detail_url(second.pk)).status_code == 404


def test_staff_and_superuser_are_not_automatically_engineers(client, organizations):
    first, second = organizations
    account = User.objects.create_superuser(email="admin@example.test")
    grant(account, first, Membership.Role.SELLER)
    client.force_login(account)

    assert list(organizations_for(account)) == [first]
    assert not organizations_for(account, role=Membership.Role.ENGINEER).exists()
    assert client.get(detail_url(second.pk)).status_code == 404


def test_deactivated_user_loses_access_even_with_stale_user_instance(organizations):
    first, _ = organizations
    account = User.objects.create_user(email="member@example.test")
    grant(account, first, Membership.Role.CUSTOMER)

    User.objects.filter(pk=account.pk).update(is_active=False)

    assert not organizations_for(account).exists()


def test_guest_cannot_open_organization_pages(client, organizations):
    first, _ = organizations
    assert client.get(reverse("accounts:organization-list")).status_code == 404
    assert client.get(detail_url(first.pk)).status_code == 404


def test_admin_can_grant_membership_via_admin_form(admin_client, organizations):
    for path in (
        "/admin/accounts/organization/",
        "/admin/accounts/organization/add/",
        "/admin/accounts/membership/",
        "/admin/accounts/membership/add/",
    ):
        assert admin_client.get(path).status_code == 200

    first, _ = organizations
    account = User.objects.create_user(email="member@example.test")
    response = admin_client.post(
        reverse("admin:accounts_membership_add"),
        {
            "user": account.pk,
            "organization": first.pk,
            "role": Membership.Role.SELLER,
            "status": Membership.Status.ACTIVE,
            "_save": "1",
        },
    )

    assert response.status_code == 302
    assert list(organizations_for(account, role=Membership.Role.SELLER)) == [first]
