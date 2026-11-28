from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpRequest
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse

from apps.accounts.models import User

from .ingestion.admin_forms import CandidateReviewForm, IngestionSourceForm
from .ingestion.review import REJECT, apply_candidate, can_review, reject_candidate
from .models import (
    AttributeDefinition,
    CatalogSource,
    Category,
    Compatibility,
    IngestedDrawing,
    IngestedPart,
    IngestionRun,
    IngestionSource,
    MachineModel,
    Manufacturer,
    Part,
    PartAlias,
    PartAttribute,
    PartRelation,
)


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "parent")
    search_fields = ("name", "slug")
    list_select_related = ("parent",)
    prepopulated_fields = {"slug": ("name",)}


@admin.register(Manufacturer)
class ManufacturerAdmin(admin.ModelAdmin):
    list_display = ("name",)
    search_fields = ("name", "normalized_name")
    readonly_fields = ("normalized_name",)


@admin.register(MachineModel)
class MachineModelAdmin(admin.ModelAdmin):
    list_display = ("name", "manufacturer", "machine_type")
    list_filter = ("machine_type",)
    search_fields = ("name", "normalized_name", "manufacturer__name")
    list_select_related = ("manufacturer",)
    autocomplete_fields = ("manufacturer",)
    readonly_fields = ("normalized_name",)


@admin.register(AttributeDefinition)
class AttributeDefinitionAdmin(admin.ModelAdmin):
    list_display = ("name", "key", "category", "data_type", "unit")
    list_filter = ("data_type", "unit")
    list_select_related = ("category",)
    search_fields = ("name", "key", "category__name")
    autocomplete_fields = ("category",)


class PartAttributeInline(admin.TabularInline):
    model = PartAttribute
    fields = (
        "definition",
        "source_numeric_value",
        "source_unit",
        "numeric_value",
        "text_value",
        "source",
    )
    autocomplete_fields = ("definition",)
    readonly_fields = ("numeric_value",)
    extra = 0


@admin.register(Part)
class PartAdmin(admin.ModelAdmin):
    list_display = ("part_no", "name", "manufacturer", "category", "publication_state")
    list_filter = ("publication_state", "risk_level", "identity_confirmed")
    list_select_related = ("manufacturer", "category")
    search_fields = ("part_no", "normalized_no", "name", "manufacturer__name")
    autocomplete_fields = ("manufacturer", "category")
    readonly_fields = ("normalized_no",)
    inlines = (PartAttributeInline,)


@admin.register(CatalogSource)
class CatalogSourceAdmin(admin.ModelAdmin):
    list_display = ("title", "reference")
    search_fields = ("title", "reference")


@admin.register(PartAlias)
class PartAliasAdmin(admin.ModelAdmin):
    list_display = ("value", "kind", "part", "source")
    list_filter = ("kind",)
    search_fields = ("value", "normalized_value", "part__part_no")
    list_select_related = ("part", "source")
    autocomplete_fields = ("part", "source")
    readonly_fields = ("normalized_value",)


@admin.register(Compatibility)
class CompatibilityAdmin(admin.ModelAdmin):
    list_display = ("part", "machine_model", "serial_from", "serial_to", "status", "source")
    list_filter = ("status",)
    search_fields = ("part__part_no", "part__name", "machine_model__name", "source__title")
    list_select_related = ("part", "machine_model__manufacturer", "source")
    autocomplete_fields = ("part", "machine_model", "source", "reviewer")


@admin.register(PartRelation)
class PartRelationAdmin(admin.ModelAdmin):
    list_display = ("source_part", "kind", "target_part", "verified", "source")
    list_filter = ("kind", "verified")
    search_fields = ("source_part__part_no", "target_part__part_no", "source__title")
    list_select_related = ("source_part", "target_part", "source")
    autocomplete_fields = ("source_part", "target_part", "source")


@admin.register(IngestionSource)
class IngestionSourceAdmin(admin.ModelAdmin):
    form = IngestionSourceForm
    list_display = ("slug", "adapter", "enabled", "metadata_allowed", "download_allowed")
    list_filter = ("enabled", "adapter")
    search_fields = ("slug", "catalog_source__title")
    list_select_related = ("catalog_source",)
    autocomplete_fields = ("catalog_source",)
    readonly_fields = ("approved_by", "approved_at", "created_at", "updated_at")

    def has_add_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return self.has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_add_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False

    def has_module_permission(self, request):
        return self.has_add_permission(request)

    def save_model(self, request, obj, form, change):
        obj.save(approve_by=request.user if form.cleaned_data["approve_now"] else None)


class EvidenceAdmin(admin.ModelAdmin):
    actions = None

    def has_view_permission(self, request, obj=None):
        return request.user.has_perm(f"catalog.view_{self.opts.model_name}")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(IngestionRun)
class IngestionRunAdmin(EvidenceAdmin):
    fields = readonly_fields = (
        "source",
        "status",
        "started_at",
        "finished_at",
        "source_snapshot",
        "stats",
        "diagnostics",
    )
    list_display = ("id", "source", "status", "started_at", "finished_at")
    list_filter = ("status", "source", "started_at")
    list_select_related = ("source",)
    search_fields = ("id", "source__slug")


@admin.register(IngestedDrawing)
class IngestedDrawingAdmin(EvidenceAdmin):
    fields = readonly_fields = (
        "source",
        "url",
        "kind",
        "status",
        "mime_type",
        "size_bytes",
        "content_sha256",
        "last_seen_run",
        "retrieved_at",
    )
    list_display = ("source", "kind", "status", "size_bytes", "retrieved_at")
    list_filter = ("source", "status", "kind", "retrieved_at")
    list_select_related = ("source", "last_seen_run__source")
    search_fields = ("url", "content_sha256")


@admin.register(IngestedPart)
class IngestedPartAdmin(EvidenceAdmin):
    change_form_template = "admin/catalog/ingestedpart/change_form.html"
    fields = readonly_fields = (
        "source",
        "page_url",
        "manufacturer_text",
        "part_no",
        "normalized_no",
        "name",
        "machine_text",
        "assembly_text",
        "position_text",
        "evidence_locator",
        "first_seen_run",
        "last_seen_run",
        "evidence_materials",
        "revision_warning",
        "state",
        "mapped_manufacturer",
        "mapped_category",
        "part",
        "reviewed_by",
        "reviewed_at",
        "review_note",
    )
    list_display = ("part_no", "name", "manufacturer_text", "source", "state", "created_at")
    list_filter = ("source", "state", "created_at")
    list_select_related = ("source",)
    search_fields = ("part_no", "normalized_no", "name", "manufacturer_text")

    @admin.display(description="Материалы (только для справки)")
    def evidence_materials(self, obj: IngestedPart) -> str:
        return "\n".join(
            f"{item.get_kind_display()} — {item.get_status_display()}: {item.url}"
            for item in obj.drawings.all().order_by("pk")
        )

    @admin.display(description="Редакции и конфликты")
    def revision_warning(self, obj: IngestedPart) -> str:
        siblings = IngestedPart.objects.filter(source=obj.source, external_key=obj.external_key)
        if siblings.filter(pk__gt=obj.pk).exists():
            return "Устаревшая редакция. Посмотрите более новую запись с этим кодом позиции."
        if siblings.exclude(pk=obj.pk).exists():
            return "Есть более ранние редакции. Сверьте историю перед решением."
        if obj.state == IngestedPart.State.CONFLICT:
            return "Найдена возможная существующая деталь. Автоматическое объединение отключено."
        return ""

    def render_change_form(self, request, context, *args, **kwargs):
        candidate = context.get("original")
        if (
            isinstance(request.user, User)
            and can_review(request.user)
            and candidate
            and (candidate.state in (IngestedPart.State.PENDING, IngestedPart.State.CONFLICT))
        ):
            context["review_url"] = reverse(
                "admin:catalog_ingestedpart_review",
                args=[candidate.pk],
                current_app=self.admin_site.name,
            )
        return super().render_change_form(request, context, *args, **kwargs)

    def get_urls(self):
        return [
            path(
                "<int:object_id>/review/",
                self.admin_site.admin_view(self.review_view),
                name="catalog_ingestedpart_review",
            ),
            *super().get_urls(),
        ]

    def review_view(self, request: HttpRequest, object_id: int):
        actor = request.user
        if not isinstance(actor, User) or not can_review(actor):
            raise PermissionDenied
        candidate = self.get_object(
            request,
            str(object_id),
        )
        if candidate is None:
            raise Http404
        change_url = reverse(
            "admin:catalog_ingestedpart_change",
            args=[object_id],
            current_app=self.admin_site.name,
        )
        form = CandidateReviewForm(actor, request.POST if request.method == "POST" else None)
        if request.method == "POST" and form.is_valid():
            data = form.cleaned_data
            try:
                if data["decision"] == REJECT:
                    reject_candidate(object_id, actor, note=data["note"])
                    self.message_user(request, "Кандидат отклонён.")
                else:
                    result = apply_candidate(
                        object_id,
                        actor,
                        decision=data["decision"],
                        note=data["note"],
                        manufacturer_id=data["manufacturer"].pk,
                        category_id=data["category"].pk,
                        existing_part_id=data.get("existing_part_id"),
                    )
                    self.message_user(
                        request,
                        {
                            "created": "Создан черновик детали.",
                            "linked": "Данные привязаны; деталь не изменена.",
                            "already_applied": "Решение уже принято; деталь не изменена.",
                            "conflict": "Есть возможный дубль. Черновик не создан.",
                        }[result.outcome],
                        level="warning" if result.outcome == "conflict" else "success",
                    )
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                return redirect(change_url)
        request.current_app = self.admin_site.name
        return TemplateResponse(
            request,
            "admin/catalog/ingestedpart/review.html",
            {
                **self.admin_site.each_context(request),
                "title": "Проверка кандидата",
                "candidate": candidate,
                "original_url": change_url,
                "revision_warning": self.revision_warning(candidate),
                "form": form,
                "opts": self.opts,
            },
        )
