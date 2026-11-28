from __future__ import annotations

from typing import Any
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import F, Q

from .normalization import normalize_article, normalize_name
from .units import CANONICAL_UNIT_CHOICES, CANONICAL_UNITS, Unit, to_canonical


def _include_derived_field(options: dict[str, Any], source: str, derived: str) -> None:
    update_fields = options.get("update_fields")
    if update_fields is not None and source in update_fields:
        options["update_fields"] = {*update_fields, derived}


def _required_code(value: str, field: str) -> str:
    if not value:
        raise ValidationError({field: "Укажите значение, содержащее значимые символы."})
    return value


class CatalogRecord(models.Model):
    created_at = models.DateTimeField("создано", auto_now_add=True)
    updated_at = models.DateTimeField("изменено", auto_now=True)

    class Meta:
        abstract = True


class Category(CatalogRecord):
    name = models.CharField("название", max_length=160)
    slug = models.SlugField("код в URL", unique=True)
    parent = models.ForeignKey(
        "self",
        models.PROTECT,
        null=True,
        blank=True,
        related_name="children",
        verbose_name="родитель",
    )

    class Meta:
        verbose_name = "категория"
        verbose_name_plural = "категории"
        ordering = ["name", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=~Q(parent_id=F("id")), name="catalog_category_not_self"
            ),
        ]

    def __str__(self) -> str:
        return self.name

    def clean(self) -> None:
        parent_id = self.parent_id
        seen = {self.pk}
        while parent_id is not None:
            if parent_id in seen:
                raise ValidationError({"parent": "Иерархия категорий не может содержать цикл."})
            seen.add(parent_id)
            parent_id = (
                Category.objects.filter(pk=parent_id).values_list("parent_id", flat=True).first()
            )

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            # Serialize changes to the small taxonomy before validating the ancestry.
            list(
                Category.objects.order_by("pk")
                .select_for_update(no_key=True)
                .values_list("pk", flat=True)
            )
        self.clean()
        super().save(*args, **kwargs)


class Manufacturer(CatalogRecord):
    name = models.CharField("название", max_length=160)
    normalized_name = models.CharField(max_length=320, unique=True, editable=False)

    class Meta:
        verbose_name = "производитель"
        verbose_name_plural = "производители"
        ordering = ["name", "pk"]

    def __str__(self) -> str:
        return self.name

    def clean(self) -> None:
        normalized = _required_code(normalize_name(self.name), "name")
        if Manufacturer.objects.filter(normalized_name=normalized).exclude(pk=self.pk).exists():
            raise ValidationError({"name": "Производитель с таким названием уже существует."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.normalized_name = _required_code(normalize_name(self.name), "name")
        _include_derived_field(kwargs, "name", "normalized_name")
        super().save(*args, **kwargs)


class MachineModel(CatalogRecord):
    manufacturer = models.ForeignKey(
        Manufacturer, models.PROTECT, related_name="machine_models", verbose_name="производитель"
    )
    name = models.CharField("модель", max_length=160)
    normalized_name = models.CharField(max_length=320, editable=False)
    machine_type = models.CharField("тип техники", max_length=100)

    class Meta:
        verbose_name = "модель техники"
        verbose_name_plural = "модели техники"
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["manufacturer", "normalized_name"], name="catalog_machine_brand_model"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.manufacturer} {self.name}"

    def clean(self) -> None:
        normalized = _required_code(normalize_name(self.name), "name")
        duplicates = MachineModel.objects.filter(
            manufacturer_id=self.manufacturer_id, normalized_name=normalized
        )
        if duplicates.exclude(pk=self.pk).exists():
            raise ValidationError({"name": "У этого производителя уже есть такая модель техники."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.normalized_name = _required_code(normalize_name(self.name), "name")
        _include_derived_field(kwargs, "name", "normalized_name")
        super().save(*args, **kwargs)


class Part(CatalogRecord):
    class RiskLevel(models.TextChoices):
        UNKNOWN = "UNKNOWN", "Не определён"
        LOW = "LOW", "Низкий"
        REVIEW = "REVIEW", "Нужна инженерная проверка"
        RESTRICTED = "RESTRICTED", "Критичная деталь"

    class PublicationState(models.TextChoices):
        DRAFT = "DRAFT", "Черновик"
        PUBLISHED = "PUBLISHED", "Опубликована"
        ARCHIVED = "ARCHIVED", "В архиве"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    category = models.ForeignKey(
        Category, models.PROTECT, related_name="parts", verbose_name="категория"
    )
    manufacturer = models.ForeignKey(
        Manufacturer, models.PROTECT, related_name="parts", verbose_name="производитель детали"
    )
    part_no = models.CharField("исходный артикул", max_length=100)
    normalized_no = models.CharField(max_length=200, db_index=True, editable=False)
    name = models.CharField("название", max_length=255)
    identity_confirmed = models.BooleanField(
        "идентичность артикула подтверждена",
        default=False,
        help_text="Источник подтверждает идентичность детали. Это не подтверждение совместимости.",
    )
    risk_level = models.CharField(
        "уровень риска", max_length=16, choices=RiskLevel.choices, default=RiskLevel.UNKNOWN
    )
    publication_state = models.CharField(
        "состояние публикации",
        max_length=16,
        choices=PublicationState.choices,
        default=PublicationState.DRAFT,
    )
    source = models.CharField("источник", max_length=255)

    class Meta:
        verbose_name = "деталь"
        verbose_name_plural = "детали"
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["manufacturer", "normalized_no"],
                condition=Q(identity_confirmed=True),
                name="catalog_confirmed_article_unique",
            ),
            models.CheckConstraint(
                condition=~Q(normalized_no="") & ~Q(source=""), name="catalog_part_article_source"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.part_no} — {self.name}"

    def _validate_category(self) -> None:
        if (
            not self._state.adding
            and self.attributes.exclude(definition__category_id=self.category_id).exists()
        ):
            raise ValidationError({"category": "Сначала удалите параметры прежней категории."})

    def clean(self) -> None:
        normalized = _required_code(normalize_article(self.part_no), "part_no")
        if (
            self.identity_confirmed
            and Part.objects.filter(
                manufacturer_id=self.manufacturer_id,
                normalized_no=normalized,
                identity_confirmed=True,
            )
            .exclude(pk=self.pk)
            .exists()
        ):
            raise ValidationError(
                {"part_no": "Этот подтверждённый артикул уже есть у производителя."}
            )
        self._validate_category()

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        self.normalized_no = _required_code(normalize_article(self.part_no), "part_no")
        self.source = self.source.strip()
        _required_code(self.source, "source")
        if not self._state.adding:
            Part.objects.select_for_update(no_key=True).get(pk=self.pk)
        self._validate_category()
        _include_derived_field(kwargs, "part_no", "normalized_no")
        super().save(*args, **kwargs)


class AttributeDefinition(CatalogRecord):
    class DataType(models.TextChoices):
        TEXT = "text", "Текст"
        NUMBER = "number", "Число"

    category = models.ForeignKey(
        Category, models.PROTECT, related_name="attribute_definitions", verbose_name="категория"
    )
    key = models.SlugField("ключ", max_length=64)
    name = models.CharField("название", max_length=160)
    data_type = models.CharField("тип значения", max_length=8, choices=DataType.choices)
    unit = models.CharField(
        "каноническая единица", max_length=12, blank=True, choices=CANONICAL_UNIT_CHOICES
    )

    class Meta:
        verbose_name = "описание параметра"
        verbose_name_plural = "описания параметров"
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["category", "key"], name="catalog_category_attribute_key"
            ),
            models.CheckConstraint(
                condition=Q(data_type="text", unit="")
                | Q(data_type="number", unit__in=CANONICAL_UNITS),
                name="catalog_attribute_type_unit",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.category})"

    def clean(self) -> None:
        if self.data_type == self.DataType.NUMBER and self.unit not in CANONICAL_UNITS:
            raise ValidationError({"unit": "Для числового параметра укажите каноническую единицу."})
        if self.data_type == self.DataType.TEXT and self.unit:
            raise ValidationError({"unit": "У текстового параметра нет единицы измерения."})
        if (
            not self._state.adding
            and AttributeDefinition.objects.filter(pk=self.pk)
            .exclude(category_id=self.category_id, data_type=self.data_type, unit=self.unit)
            .exists()
            and self.values.exists()
        ):
            raise ValidationError("Нельзя менять категорию, тип или единицу параметра с записями.")

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            AttributeDefinition.objects.select_for_update(no_key=True).get(pk=self.pk)
        self.clean()
        super().save(*args, **kwargs)


class PartAttribute(CatalogRecord):
    part = models.ForeignKey(Part, models.CASCADE, related_name="attributes", verbose_name="деталь")
    definition = models.ForeignKey(
        AttributeDefinition, models.PROTECT, related_name="values", verbose_name="параметр"
    )
    source_numeric_value = models.DecimalField(
        "исходное число", max_digits=20, decimal_places=6, blank=True, null=True
    )
    source_unit = models.CharField(
        "исходная единица", max_length=12, choices=Unit.choices, blank=True
    )
    numeric_value = models.DecimalField(
        "приведённое число", max_digits=30, decimal_places=9, blank=True, null=True, editable=False
    )
    text_value = models.CharField("текст", max_length=255, blank=True)
    source = models.CharField("источник измерения", max_length=255, blank=True)

    class Meta:
        verbose_name = "значение параметра"
        verbose_name_plural = "значения параметров"
        indexes = [
            models.Index(
                fields=["definition", "numeric_value"],
                condition=Q(numeric_value__isnull=False),
                name="catalog_attr_definition_num",
            ),
        ]
        constraints = [
            models.UniqueConstraint(fields=["part", "definition"], name="catalog_part_attribute"),
            models.CheckConstraint(
                condition=(
                    Q(numeric_value__isnull=True, source_numeric_value__isnull=True, source_unit="")
                    & ~Q(text_value="")
                )
                | (
                    Q(
                        numeric_value__isnull=False,
                        source_numeric_value__isnull=False,
                        text_value="",
                    )
                    & Q(source_unit__in=Unit.values)
                ),
                name="catalog_attribute_value_shape",
            ),
        ]

    def __str__(self) -> str:
        return str(self.definition)

    def clean(self) -> None:
        if self.part_id is None or self.definition_id is None:
            return
        if self.part.category_id != self.definition.category_id:
            raise ValidationError({"definition": "Параметр относится к другой категории."})

        self.numeric_value = None
        self.text_value = self.text_value.strip()
        if self.definition.data_type == AttributeDefinition.DataType.TEXT:
            if not self.text_value or self.source_numeric_value is not None or self.source_unit:
                raise ValidationError("Для текстового параметра заполните только текст.")
            return

        value = self.source_numeric_value
        if value is None or not self.source_unit or self.text_value:
            raise ValidationError("Для числового параметра укажите только число и его единицу.")
        try:
            self.numeric_value = to_canonical(value, self.source_unit, self.definition.unit)
        except ValueError as exc:
            raise ValidationError({"source_unit": str(exc)}) from exc

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        part = Part.objects.select_for_update(no_key=True).filter(pk=self.part_id).first()
        definition = (
            AttributeDefinition.objects.select_for_update(no_key=True)
            .filter(pk=self.definition_id)
            .first()
        )
        if part is None or definition is None:
            raise ValidationError("Укажите существующую деталь и описание параметра.")
        self.part, self.definition = part, definition
        self.full_clean(validate_unique=False, validate_constraints=False)
        for source_field in ("definition", "definition_id", "source_numeric_value", "source_unit"):
            _include_derived_field(kwargs, source_field, "numeric_value")
        super().save(*args, **kwargs)


class CatalogSource(CatalogRecord):
    title = models.CharField("название", max_length=255)
    reference = models.CharField("ссылка или реквизиты документа", max_length=500)

    class Meta:
        verbose_name = "источник каталога"
        verbose_name_plural = "источники каталога"
        constraints = [
            models.CheckConstraint(
                condition=~Q(title__regex=r"^\s*$") & ~Q(reference__regex=r"^\s*$"),
                name="catalog_source_has_reference",
            ),
        ]

    def __str__(self) -> str:
        return self.title


class PartAlias(CatalogRecord):
    class Kind(models.TextChoices):
        ARTICLE = "ARTICLE", "Альтернативный артикул той же детали"
        SYNONYM = "SYNONYM", "Синоним названия"

    part = models.ForeignKey(Part, models.CASCADE, related_name="aliases", verbose_name="деталь")
    kind = models.CharField("тип", max_length=8, choices=Kind.choices)
    value = models.CharField("исходное обозначение", max_length=160)
    normalized_value = models.CharField(
        "нормализованное обозначение", max_length=480, db_index=True, editable=False
    )
    source = models.ForeignKey(CatalogSource, models.PROTECT, verbose_name="источник")

    class Meta:
        verbose_name = "обозначение детали"
        verbose_name_plural = "обозначения деталей"
        constraints = [
            models.UniqueConstraint(
                fields=["part", "kind", "normalized_value"], name="catalog_part_alias_unique"
            ),
            models.CheckConstraint(
                condition=Q(kind__in=("ARTICLE", "SYNONYM")) & ~Q(normalized_value=""),
                name="catalog_part_alias_valid",
            ),
        ]

    def __str__(self) -> str:
        return self.value

    def _normalized(self) -> str:
        normalizer = normalize_article if self.kind == self.Kind.ARTICLE else normalize_name
        value = _required_code(normalizer(self.value), "value")
        if len(value) > 480:
            raise ValidationError({"value": "Обозначение слишком длинное после нормализации."})
        return value

    def clean(self) -> None:
        duplicate = PartAlias.objects.filter(
            part_id=self.part_id, kind=self.kind, normalized_value=self._normalized()
        ).exclude(pk=self.pk)
        if duplicate.exists():
            raise ValidationError({"value": "Для этой детали уже есть такое обозначение."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.normalized_value = self._normalized()
        _include_derived_field(kwargs, "value", "normalized_value")
        _include_derived_field(kwargs, "kind", "normalized_value")
        super().save(*args, **kwargs)


class Compatibility(CatalogRecord):
    class Status(models.TextChoices):
        VERIFIED = "VERIFIED", "Совместимость подтверждена"
        UNKNOWN = "UNKNOWN", "Совместимость не установлена"
        INCOMPATIBLE = "INCOMPATIBLE", "Несовместима"

    part = models.ForeignKey(
        Part, models.CASCADE, related_name="compatibilities", verbose_name="деталь"
    )
    machine_model = models.ForeignKey(
        MachineModel, models.PROTECT, related_name="compatibilities", verbose_name="модель техники"
    )
    serial_from = models.PositiveBigIntegerField("серийный номер от", blank=True, null=True)
    serial_to = models.PositiveBigIntegerField("серийный номер до", blank=True, null=True)
    status = models.CharField(
        "совместимость", choices=Status.choices, max_length=12, default=Status.UNKNOWN
    )
    source = models.ForeignKey(
        CatalogSource, models.PROTECT, blank=True, null=True, verbose_name="источник"
    )
    evidence = models.TextField("обоснование (страница, таблица или вывод)", blank=True)
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        models.PROTECT,
        blank=True,
        null=True,
        related_name="catalog_compatibility_reviews",
        verbose_name="проверил",
    )

    class Meta:
        verbose_name = "правило совместимости"
        verbose_name_plural = "правила совместимости"
        constraints = [
            models.UniqueConstraint(
                fields=["part", "machine_model", "serial_from", "serial_to"],
                nulls_distinct=False,
                name="catalog_compatibility_scope_unique",
            ),
            models.CheckConstraint(
                condition=Q(serial_from__isnull=True)
                | Q(serial_to__isnull=True)
                | Q(serial_from__lte=F("serial_to")),
                name="catalog_compatibility_serial_order",
            ),
            models.CheckConstraint(
                condition=Q(status="UNKNOWN")
                | (
                    Q(
                        status__in=("VERIFIED", "INCOMPATIBLE"),
                        source__isnull=False,
                        reviewer__isnull=False,
                    )
                    & ~Q(evidence__regex=r"^\s*$")
                ),
                name="catalog_compatibility_has_evidence",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.part} / {self.machine_model}: {self.get_status_display()}"

    def clean(self) -> None:
        if (
            self.serial_from is not None
            and self.serial_to is not None
            and self.serial_from > self.serial_to
        ):
            raise ValidationError({"serial_to": "Верхняя граница меньше нижней."})
        if self.status == self.Status.UNKNOWN:
            return
        errors = {}
        if self.source_id is None:
            errors["source"] = "Укажите источник решения."
        if not self.evidence.strip():
            errors["evidence"] = "Добавьте обоснование решения."
        if self.reviewer_id is None:
            errors["reviewer"] = "Укажите, кто проверил источник."
        if errors:
            raise ValidationError(errors)

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean(validate_unique=False, validate_constraints=False)
        super().save(*args, **kwargs)


class PartRelation(CatalogRecord):
    class Kind(models.TextChoices):
        ANALOGUE = "ANALOGUE", "Аналог"
        SUPERSEDES = "SUPERSEDES", "Заменяет"

    source_part = models.ForeignKey(
        Part, models.CASCADE, related_name="outgoing_relations", verbose_name="исходная деталь"
    )
    target_part = models.ForeignKey(
        Part, models.CASCADE, related_name="incoming_relations", verbose_name="связанная деталь"
    )
    kind = models.CharField("вид связи", max_length=10, choices=Kind.choices)
    source = models.ForeignKey(CatalogSource, models.PROTECT, verbose_name="источник")
    verified = models.BooleanField("связь подтверждена источником", default=False)
    evidence = models.TextField("обоснование", blank=True)

    class Meta:
        verbose_name = "связь между деталями"
        verbose_name_plural = "связи между деталями"
        constraints = [
            models.UniqueConstraint(
                fields=["source_part", "target_part", "kind"], name="catalog_part_relation_unique"
            ),
            models.CheckConstraint(
                condition=~Q(source_part=F("target_part")), name="catalog_relation_not_self"
            ),
            models.CheckConstraint(
                condition=Q(verified=False) | ~Q(evidence__regex=r"^\s*$"),
                name="catalog_relation_has_evidence",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.source_part} → {self.target_part}"
