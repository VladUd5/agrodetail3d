from django.contrib.auth.models import AnonymousUser
from django.db.models import QuerySet

from apps.accounts.models import Membership, Organization, User
from apps.accounts.permissions import organizations_for

from .models import ProviderProfile, ReviewStatus


def provider_organizations_for(
    user: User | AnonymousUser, kind: str, *, include_suspended: bool = False
) -> QuerySet[Organization]:
    if kind not in ProviderProfile.Kind.values:
        return Organization.objects.none()
    return organizations_for(user, role=Membership.Role(kind), include_suspended=include_suspended)


def approved_profiles() -> QuerySet[ProviderProfile]:
    return ProviderProfile.objects.filter(
        status=ReviewStatus.VERIFIED, organization__status=Organization.Status.VERIFIED
    )


def publishable_profiles_for(user: User | AnonymousUser, kind: str) -> QuerySet[ProviderProfile]:
    """Only an active member in the matching role may publish on an approved profile."""
    return approved_profiles().filter(
        kind=kind, organization__in=provider_organizations_for(user, kind)
    )
