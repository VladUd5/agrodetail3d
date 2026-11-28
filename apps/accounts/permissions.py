from django.contrib.auth.models import AnonymousUser
from django.db.models import Exists, OuterRef, QuerySet

from .models import MachineInstance, Membership, Organization, User


def fleet_machines_for(user: User | AnonymousUser) -> QuerySet[MachineInstance]:
    """A personal fleet is never shared by organization or staff membership."""
    if not user.is_authenticated or user.pk is None:
        return MachineInstance.objects.none()
    return MachineInstance.objects.filter(owner_id=user.pk, owner__is_active=True).select_related(
        "machine_model__manufacturer"
    )


def organizations_for(
    user: User | AnonymousUser,
    *,
    role: Membership.Role | None = None,
    include_suspended: bool = False,
) -> QuerySet[Organization]:
    """Scope organization reads to live membership; pass a role for role-specific access."""
    if not user.is_authenticated or user.pk is None:
        return Organization.objects.none()

    memberships = Membership.objects.filter(
        user_id=user.pk,
        user__is_active=True,
        organization_id=OuterRef("pk"),
        status=Membership.Status.ACTIVE,
        role__in=Membership.Role.values,
    )
    if role is not None:
        memberships = memberships.filter(role=role)

    organizations = Organization.objects.filter(Exists(memberships))
    if include_suspended:
        return organizations.filter(status__in=Organization.Status.values)
    return organizations.filter(
        status__in=(Organization.Status.PENDING, Organization.Status.VERIFIED)
    )
