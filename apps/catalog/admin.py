from django.contrib import admin

from .models import (
    AttributeDefinition,
    CatalogSource,
    Category,
    Compatibility,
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
