from typing import cast

from django import forms
from django.core.exceptions import ValidationError

from apps.catalog.models import Part
from apps.catalog.selectors import published_parts

from .models import Equipment, ProductOffer, ProviderProfile, ServiceOffer
from .offer_selectors import manageable_profiles
from .offer_services import DUPLICATE_SKU, rubles_to_minor


class ProfileForm(forms.ModelForm):
    class Meta:
        model = ProviderProfile
        fields = ("display_name", "location", "contacts", "description")
        widgets = {"description": forms.Textarea(attrs={"rows": 4})}


class EquipmentForm(forms.ModelForm):
    class Meta:
        model = Equipment
        fields = (
            "name",
            "technology",
            "material",
            "max_x_mm",
            "max_y_mm",
            "max_z_mm",
            "tolerance_mm",
            "proof_reference",
        )
        help_texts = {
            "proof_reference": "Только для модератора. Не добавляйте ссылки с токенами или персональные данные.",
        }


class ProfileChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj: ProviderProfile) -> str:
        return f"{obj.display_name} — {obj.organization}"


class OfferForm(forms.ModelForm):
    price_rubles = forms.CharField(
        label="Цена, ₽",
        required=False,
        widget=forms.TextInput(attrs={"inputmode": "decimal", "maxlength": 32}),
        help_text="До двух знаков после запятой.",
    )

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance._state.adding:
            profile = cast(forms.ModelChoiceField, self.fields["profile"])
            profile.queryset = manageable_profiles(user, self.instance.provider_kind)
        else:
            self.fields.pop("profile")
            self.initial["price_rubles"] = self.instance.price_rubles

    def clean(self):
        data = super().clean() or self.cleaned_data
        if data.get("pricing_type") == ServiceOffer.PricingType.ON_REQUEST:
            self.instance.price_minor = None
        elif "price_rubles" in data:
            if not data["price_rubles"]:
                self.add_error("price_rubles", "Укажите цену.")
            else:
                try:
                    self.instance.price_minor = rubles_to_minor(data["price_rubles"])
                except ValidationError as exc:
                    self.add_error("price_rubles", exc)
        return data


class ProductOfferForm(OfferForm):
    class Meta:
        model = ProductOffer
        field_classes = {"profile": ProfileChoiceField}
        fields = (
            "profile",
            "part",
            "seller_sku",
            "price_rubles",
            "stock",
            "lead_time_days",
            "description",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        choices = published_parts()
        if not self.instance._state.adding:
            choices = choices | Part.objects.filter(pk=self.instance.part_id)
        part = cast(forms.ModelChoiceField, self.fields["part"])
        part.queryset = choices.select_related("manufacturer").order_by("name", "pk")

    def clean(self):
        data = super().clean()
        profile_id = self.instance.profile_id
        if self.instance._state.adding and data.get("profile"):
            profile_id = data["profile"].pk
        sku = data.get("seller_sku")
        if (
            profile_id
            and sku
            and ProductOffer.objects.filter(profile_id=profile_id, seller_sku=sku)
            .exclude(pk=self.instance.pk)
            .exists()
        ):
            self.add_error("seller_sku", DUPLICATE_SKU)
        return data


class ServiceOfferForm(OfferForm):
    class Meta:
        model = ServiceOffer
        field_classes = {"profile": ProfileChoiceField}
        fields = (
            "profile",
            "title",
            "technology",
            "material",
            "pricing_type",
            "price_rubles",
            "lead_time_days",
            "description",
            "limitations",
        )
