from django.contrib.auth.models import AnonymousUser
from django.db.models import QuerySet

from apps.accounts.models import User
from apps.catalog.selectors import published_parts

from .models import Offer, ProductOffer, ProviderProfile, ServiceOffer
from .permissions import approved_profiles, provider_organizations_for


def manageable_profiles(user: User | AnonymousUser, kind: str) -> QuerySet[ProviderProfile]:
    return ProviderProfile.objects.filter(
        kind=kind,
        organization__in=provider_organizations_for(user, kind, include_suspended=True),
    ).select_related("organization")


def private_offers[OfferType: Offer](
    user: User | AnonymousUser, model: type[OfferType]
) -> QuerySet[OfferType]:
    offers = model._default_manager.filter(
        profile__in=manageable_profiles(user, model.provider_kind)
    )
    related = (
        ("profile__organization", "part") if model is ProductOffer else ("profile__organization",)
    )
    return offers.select_related(*related).order_by("-updated_at", "pk")


def public_products() -> QuerySet[ProductOffer]:
    return (
        ProductOffer.objects.filter(
            active=True,
            blocked=False,
            profile__in=approved_profiles().filter(kind=ProductOffer.provider_kind),
            part__in=published_parts(),
        )
        .select_related("profile", "part")
        .order_by("price_minor", "pk")
    )


def public_services() -> QuerySet[ServiceOffer]:
    return (
        ServiceOffer.objects.filter(
            active=True,
            blocked=False,
            profile__in=approved_profiles().filter(kind=ServiceOffer.provider_kind),
        )
        .select_related("profile")
        .order_by("title", "pk")
    )
