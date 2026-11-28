import re
from decimal import Decimal
from uuid import UUID

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404

from apps.accounts.models import Organization, User
from apps.catalog.selectors import published_parts

from .models import Offer, ProductOffer, ProviderProfile
from .offer_selectors import manageable_profiles
from .permissions import publishable_profiles_for

MAX_PRICE_MINOR = 2_147_483_647
DUPLICATE_SKU = "Этот артикул уже используется в организации."
DUPLICATE_SERVICE_CODE = "Этот код услуги уже используется в организации."


def rubles_to_minor(raw: str) -> int:
    value = raw.strip()
    if len(value) > 32 or not re.fullmatch(r"[0-9]+(?:[.,][0-9]{1,2})?", value):
        raise ValidationError("Введите неотрицательную сумму, не более двух знаков после запятой.")
    numerator, denominator = Decimal(value.replace(",", ".")).as_integer_ratio()
    minor = numerator * 100 // denominator
    if minor > MAX_PRICE_MINOR:
        raise ValidationError("Максимальная цена — 21 474 836,47 ₽.")
    return minor


def _lock_managed_profile(user: User | AnonymousUser, offer: Offer) -> ProviderProfile:
    Organization.objects.select_for_update(no_key=True).get(pk=offer.profile.organization_id)
    profile = (
        manageable_profiles(user, offer.provider_kind)
        .select_for_update(no_key=True, of=("self",))
        .filter(pk=offer.profile_id)
        .first()
    )
    if profile is None:
        raise Http404
    offer.profile = profile
    return profile


def _require_published_part(part_id: UUID) -> None:
    if not published_parts().select_for_update(no_key=True).filter(pk=part_id).first():
        raise ValidationError({"part": "Выберите опубликованную деталь."})


def save_offer(user: User | AnonymousUser, offer: Offer, *, previous_part_id: UUID | None) -> None:
    try:
        with transaction.atomic():
            _lock_managed_profile(user, offer)
            if isinstance(offer, ProductOffer) and offer.part_id != previous_part_id:
                _require_published_part(offer.part_id)
            offer.clean()
            offer.save()
    except IntegrityError as exc:
        constraint = getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
        if constraint == "market_product_profile_sku":
            raise ValidationError({"seller_sku": DUPLICATE_SKU}) from exc
        if constraint == "market_service_profile_code":
            raise ValidationError({"service_code": DUPLICATE_SERVICE_CODE}) from exc
        raise


@transaction.atomic
def set_offer_active(user: User | AnonymousUser, offer: Offer, *, active: bool) -> None:
    profile = _lock_managed_profile(user, offer)
    if active:
        if offer.blocked:
            raise ValidationError("Предложение заблокировано модератором.")
        if not publishable_profiles_for(user, offer.provider_kind).filter(pk=profile.pk).exists():
            raise ValidationError("Для публикации нужны подтверждённый профиль и организация.")
        if isinstance(offer, ProductOffer):
            _require_published_part(offer.part_id)
    if offer.active != active:
        offer.active = active
        offer.save(update_fields=("active", "updated_at"))
