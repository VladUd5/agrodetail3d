from django import forms
from django.contrib import admin
from django.utils import timezone

from .models import Equipment, ProductOffer, ProviderProfile, ReviewStatus, ServiceOffer


class ReviewForm(forms.ModelForm):
    review_revision = forms.IntegerField(widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["review_revision"].initial = self.instance.revision

    def clean(self):
        data = super().clean() or self.cleaned_data
        if data.get("review_revision") != self.instance.revision:
            self.add_error(None, "Данные изменились. Откройте актуальную версию перед решением.")
        if data.get("status") not in (ReviewStatus.VERIFIED, ReviewStatus.REJECTED):
            self.add_error("status", "Выберите подтверждение или отклонение.")
        if data.get("status") == ReviewStatus.REJECTED and not data.get("review_note"):
            self.add_error("review_note", "Укажите причину отклонения.")
        return data


class ProfileReviewForm(ReviewForm):
    class Meta:
        model = ProviderProfile
        fields = ("status", "review_note")


class EquipmentReviewForm(ReviewForm):
    class Meta:
        model = Equipment
        fields = ("status", "review_note")

    def clean(self):
        data = super().clean() or self.cleaned_data
        if (
            data.get("status") == ReviewStatus.VERIFIED
            and not self.instance.proof_reference.strip()
        ):
            self.add_error("status", "Для подтверждения требуются реквизиты документа.")
        return data


class ReviewAdmin(admin.ModelAdmin):
    actions = None

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def _can_moderate(self, request):
        permission = f"marketplace.moderate_{self.model._meta.model_name}"
        return request.user.has_perm(permission)

    def has_view_permission(self, request, obj=None):
        return self._can_moderate(request) or super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        return self._can_moderate(request) and (obj is None or obj.status == ReviewStatus.PENDING)

    def get_queryset(self, request):
        records = super().get_queryset(request)
        match = request.resolver_match
        if request.method == "POST" and match and match.url_name.endswith("_change"):
            # Django wraps the change form POST in an atomic block.
            return records.select_for_update(of=("self",))
        return records

    def save_model(self, request, obj, form, change):
        obj.reviewed_by = request.user
        obj.reviewed_at = timezone.now()
        obj.revision += 1
        super().save_model(request, obj, form, change)


@admin.register(ProviderProfile)
class ProviderProfileAdmin(ReviewAdmin):
    form = ProfileReviewForm
    list_display = ("display_name", "organization", "kind", "status", "updated_at")
    list_filter = ("status", "kind")
    list_select_related = ("organization",)
    search_fields = ("display_name", "organization__legal_name")
    readonly_fields = (
        "organization",
        "kind",
        "display_name",
        "location",
        "contacts",
        "description",
        "reviewed_by",
        "reviewed_at",
    )
    fields = (*readonly_fields, "status", "review_note", "review_revision")


@admin.register(Equipment)
class EquipmentAdmin(ReviewAdmin):
    form = EquipmentReviewForm
    list_display = ("name", "profile", "technology", "status", "updated_at")
    list_filter = ("status", "technology")
    list_select_related = ("profile",)
    search_fields = ("name", "profile__display_name")
    readonly_fields = (
        "profile",
        "name",
        "technology",
        "material",
        "max_x_mm",
        "max_y_mm",
        "max_z_mm",
        "tolerance_mm",
        "proof_reference",
        "reviewed_by",
        "reviewed_at",
    )
    fields = (*readonly_fields, "status", "review_note", "review_revision")


class OfferModerationForm(forms.ModelForm):
    def clean(self):
        data = super().clean() or self.cleaned_data
        if "blocked" in self.changed_data and not data.get("block_reason"):
            self.add_error("block_reason", "Укажите причину решения.")
        return data


class OfferAdmin(admin.ModelAdmin):
    form = OfferModerationForm
    actions = None
    offer_fields: tuple[str, ...] = ()
    list_display = ("offer_summary", "profile", "active", "blocked", "updated_at")
    list_select_related = ("profile__organization",)
    list_filter = ("active", "blocked")

    def get_readonly_fields(self, request, obj=None):
        return ("profile", *self.offer_fields, "active", "reviewed_by", "reviewed_at")

    def get_fields(self, request, obj=None):
        return (*self.get_readonly_fields(request, obj), "blocked", "block_reason")

    @admin.display(description="Предложение")
    def offer_summary(self, obj):
        return str(obj)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.has_perm(f"marketplace.moderate_{self.model._meta.model_name}")

    def get_queryset(self, request):
        records = super().get_queryset(request)
        match = request.resolver_match
        if request.method == "POST" and match and match.url_name.endswith("_change"):
            return records.select_for_update(of=("self",))
        return records

    def save_model(self, request, obj, form, change):
        if form.has_changed():
            obj.reviewed_by = request.user
            obj.reviewed_at = timezone.now()
            obj.save(update_fields=("blocked", "block_reason", "reviewed_by", "reviewed_at"))


@admin.register(ProductOffer)
class ProductOfferAdmin(OfferAdmin):
    offer_fields = ("part", "seller_sku", "price_minor", "stock", "lead_time_days", "description")


@admin.register(ServiceOffer)
class ServiceOfferAdmin(OfferAdmin):
    offer_fields = (
        "service_code",
        "title",
        "technology",
        "material",
        "pricing_type",
        "price_minor",
        "lead_time_days",
        "description",
        "limitations",
    )
