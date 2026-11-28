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


def _digest_validator(value: str) -> None:
    import re

    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValidationError("Ожидается нижний регистр SHA-256.")


class IngestionSource(CatalogRecord):
    class Adapter(models.TextChoices):
        HTML_TABLE = "HTML_TABLE", "Таблица HTML"
        PART_LINKS = "PART_LINKS", "Список ссылок на детали"
        PDF_INDEX = "PDF_INDEX", "Указатель каталогов PDF"

    slug = models.SlugField("код источника", max_length=64, unique=True)
    catalog_source = models.ForeignKey(
        CatalogSource, models.PROTECT, verbose_name="источник каталога"
    )
    enabled = models.BooleanField("разрешён запуск", default=False)
    adapter = models.CharField("адаптер", max_length=32, choices=Adapter.choices)
    seed_url = models.CharField("начальная страница", max_length=500)
    allowed_hosts = models.JSONField("разрешённые хосты", default=list)
    allowed_path_prefixes = models.JSONField("разрешённые пути по хостам", default=dict)
    adapter_config = models.JSONField("настройки адаптера", default=dict)
    rights_reference = models.CharField("основание разрешения", max_length=500, blank=True)
    metadata_allowed = models.BooleanField("разрешён сбор метаданных", default=False)
    download_allowed = models.BooleanField("разрешено хранение файлов", default=False)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
        verbose_name="одобрил",
    )
    approved_at = models.DateTimeField("дата одобрения", null=True, blank=True, editable=False)
    min_interval_seconds = models.PositiveSmallIntegerField("интервал запросов, с", default=2)

    POLICY_FIELDS = (
        "slug",
        "catalog_source_id",
        "adapter",
        "seed_url",
        "allowed_hosts",
        "allowed_path_prefixes",
        "adapter_config",
        "rights_reference",
        "metadata_allowed",
        "download_allowed",
        "min_interval_seconds",
    )

    class Meta:
        verbose_name = "источник импорта"
        verbose_name_plural = "источники импорта"
        constraints = [
            models.CheckConstraint(
                condition=Q(download_allowed=False) | Q(metadata_allowed=True),
                name="catalog_ingest_download_rights",
            ),
            models.CheckConstraint(
                condition=Q(approved_by__isnull=True, approved_at__isnull=True)
                | Q(approved_by__isnull=False, approved_at__isnull=False),
                name="catalog_ingest_approval_pair",
            ),
            models.CheckConstraint(
                condition=Q(enabled=False)
                | (
                    Q(metadata_allowed=True, approved_by__isnull=False, approved_at__isnull=False)
                    & ~Q(rights_reference__regex=r"^\s*$")
                ),
                name="catalog_ingest_enabled_rights",
            ),
            models.CheckConstraint(
                condition=Q(min_interval_seconds__range=(2, 60)),
                name="catalog_ingest_interval",
            ),
            models.CheckConstraint(
                condition=Q(adapter__in=("HTML_TABLE", "PART_LINKS", "PDF_INDEX")),
                name="catalog_ingest_adapter",
            ),
        ]

    def __str__(self) -> str:
        return self.slug

    def scope(self) -> dict[str, Any]:
        return {field: getattr(self, field) for field in self.POLICY_FIELDS}

    def clean(self) -> None:
        from .ingestion.adapters import validate_adapter_config
        from .ingestion.http import IngestionError, SourcePolicy

        if (
            not isinstance(self.allowed_hosts, list)
            or not isinstance(self.allowed_path_prefixes, dict)
            or any(not isinstance(paths, list) for paths in self.allowed_path_prefixes.values())
        ):
            raise ValidationError("Укажите список хостов и словарь списков путей.")
        try:
            policy = SourcePolicy(self.allowed_hosts, self.allowed_path_prefixes)
            policy.validate(self.seed_url)
            validate_adapter_config(self.adapter, self.adapter_config)
        except IngestionError as exc:
            raise ValidationError(exc.message) from exc
        if self.download_allowed and not self.metadata_allowed:
            raise ValidationError("Для хранения файлов сначала разрешите сбор метаданных.")

    @transaction.atomic
    def save(self, *args: Any, approve_by=None, **kwargs: Any) -> None:
        from django.utils import timezone

        previous = None
        if not self._state.adding:
            previous = IngestionSource.objects.select_for_update().get(pk=self.pk)

        if previous is None or self.scope() != previous.scope():
            if previous is None and self.enabled:
                raise ValidationError("Новый источник сначала сохраняется выключенным.")
            self.enabled = False
            self.approved_by = None
            self.approved_at = None
        elif approve_by is not None:
            if not approve_by.pk or not approve_by.is_active or not approve_by.is_superuser:
                raise ValidationError("Одобрить источник может только активный суперпользователь.")
            self.enabled = True
            self.approved_by = approve_by
            self.approved_at = timezone.now()
        else:
            if self.enabled and not previous.enabled:
                raise ValidationError("Для запуска требуется явное повторное одобрение.")
            self.approved_by_id = previous.approved_by_id if self.enabled else None
            self.approved_at = previous.approved_at if self.enabled else None

        self.full_clean()
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = {
                *kwargs["update_fields"],
                "enabled",
                "approved_by",
                "approved_at",
            }
        super().save(*args, **kwargs)


class IngestionRun(CatalogRecord):
    class Status(models.TextChoices):
        RUNNING = "RUNNING", "Выполняется"
        SUCCEEDED = "SUCCEEDED", "Завершён"
        PARTIAL = "PARTIAL", "Завершён частично"
        FAILED = "FAILED", "Ошибка"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    source = models.ForeignKey(IngestionSource, models.PROTECT, verbose_name="источник")
    status = models.CharField("состояние", max_length=16, choices=Status.choices)
    started_at = models.DateTimeField("начат")
    finished_at = models.DateTimeField("завершён", null=True, blank=True)
    source_snapshot = models.JSONField("конфигурация на момент запуска")
    stats = models.JSONField("счётчики", default=dict, blank=True)
    diagnostics = models.JSONField("диагностика", default=list, blank=True)

    class Meta:
        verbose_name = "запуск импорта"
        verbose_name_plural = "запуски импорта"
        indexes = [models.Index(fields=["source", "started_at"], name="catalog_ingest_started")]
        constraints = [
            models.UniqueConstraint(
                fields=["source"],
                condition=Q(status="RUNNING"),
                name="catalog_ingest_one_run",
            ),
            models.CheckConstraint(
                condition=Q(status="RUNNING", finished_at__isnull=True)
                | Q(
                    status__in=("SUCCEEDED", "PARTIAL", "FAILED"),
                    finished_at__isnull=False,
                    finished_at__gte=F("started_at"),
                ),
                name="catalog_ingest_run_state",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.source.slug} / {self.started_at:%Y-%m-%d %H:%M:%S}"

    def clean(self) -> None:
        if not isinstance(self.stats, dict) or any(
            type(value) is not int or value < 0 for value in self.stats.values()
        ):
            raise ValidationError("Допустимы только неотрицательные счётчики.")
        if (
            not isinstance(self.diagnostics, list)
            or len(self.diagnostics) > 200
            or any(
                not isinstance(item, dict)
                or not item.keys() <= {"code", "url", "locator", "message"}
                or not {"code", "message"} <= item.keys()
                or any(not isinstance(value, str) or len(value) > 500 for value in item.values())
                for item in self.diagnostics
            )
        ):
            raise ValidationError("Некорректный формат диагностики.")


class IngestedDrawing(CatalogRecord):
    class Kind(models.TextChoices):
        ASSEMBLY = "ASSEMBLY", "Сборочная схема"
        PART_DRAWING = "PART_DRAWING", "Чертёж детали"
        CATALOG_PDF = "CATALOG_PDF", "Каталог PDF"
        UNKNOWN = "UNKNOWN", "Тип не подтверждён"

    class Status(models.TextChoices):
        LINK_ONLY = "LINK_ONLY", "Только ссылка"
        QUARANTINED = "QUARANTINED", "В карантине"
        REJECTED = "REJECTED", "Отклонён"

    source = models.ForeignKey(IngestionSource, models.PROTECT, verbose_name="источник")
    url = models.CharField("адрес в источнике", max_length=500)
    url_key = models.CharField(max_length=64, validators=[_digest_validator])
    content_sha256 = models.CharField(
        "SHA-256 содержимого",
        max_length=64,
        blank=True,
        validators=[_digest_validator],
    )
    kind = models.CharField("вид документа", max_length=24, choices=Kind.choices)
    status = models.CharField("состояние", max_length=16, choices=Status.choices)
    mime_type = models.CharField("тип содержимого", max_length=64, blank=True)
    size_bytes = models.PositiveBigIntegerField("размер, байт", null=True, blank=True)
    storage_key = models.CharField(max_length=100, blank=True, editable=False)
    last_seen_run = models.ForeignKey(IngestionRun, models.PROTECT, verbose_name="последний запуск")
    retrieved_at = models.DateTimeField("получен", null=True, blank=True)

    class Meta:
        verbose_name = "материал из источника"
        verbose_name_plural = "материалы из источников"
        constraints = [
            models.UniqueConstraint(
                fields=["source", "url_key", "content_sha256"],
                name="catalog_ingest_drawing_revision",
            ),
            models.CheckConstraint(
                condition=Q(
                    url_key__regex=r"^[0-9a-f]{64}$",
                    kind__in=(
                        "ASSEMBLY",
                        "PART_DRAWING",
                        "CATALOG_PDF",
                        "UNKNOWN",
                    ),
                )
                & ~Q(url__regex=r"^\s*$")
                & (
                    Q(
                        status="QUARANTINED",
                        content_sha256__regex=r"^[0-9a-f]{64}$",
                        size_bytes__gt=0,
                        size_bytes__isnull=False,
                        retrieved_at__isnull=False,
                        mime_type__in=("application/pdf", "image/png", "image/jpeg"),
                        storage_key__regex=r"^sha256/[0-9a-f]{2}/[0-9a-f]{64}\.(pdf|png|jpg)$",
                    )
                    | Q(
                        status__in=("LINK_ONLY", "REJECTED"),
                        storage_key="",
                        content_sha256="",
                        mime_type="",
                        size_bytes__isnull=True,
                        retrieved_at__isnull=True,
                    )
                ),
                name="catalog_ingest_drawing_state",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.source.slug} / {self.get_kind_display()} #{self.pk}"

    def clean(self) -> None:
        from hashlib import sha256

        from .ingestion.http import IngestionError, canonicalize_url

        if self.last_seen_run_id and self.last_seen_run.source_id != self.source_id:
            raise ValidationError("Запуск должен относиться к источнику материала.")
        try:
            canonical = canonicalize_url(self.url)
        except IngestionError as exc:
            raise ValidationError(exc.message) from exc
        if canonical != self.url or sha256(canonical.encode()).hexdigest() != self.url_key:
            raise ValidationError("Адрес материала и его ключ не совпадают.")
        if self.status == self.Status.QUARANTINED:
            extension = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}.get(
                self.mime_type
            )
            digest = self.content_sha256
            if self.storage_key != f"sha256/{digest[:2]}/{digest}.{extension}":
                raise ValidationError("Некорректный ключ карантина.")


class IngestedPart(CatalogRecord):
    class State(models.TextChoices):
        PENDING = "PENDING", "Ожидает проверки"
        CONFLICT = "CONFLICT", "Конфликт"
        APPLIED = "APPLIED", "Связана с деталью"
        REJECTED = "REJECTED", "Отклонена"

    source = models.ForeignKey(IngestionSource, models.PROTECT, verbose_name="источник")
    external_key = models.CharField(max_length=64, validators=[_digest_validator])
    payload_sha256 = models.CharField(max_length=64, validators=[_digest_validator])
    page_url = models.CharField("страница источника", max_length=500)
    manufacturer_text = models.CharField("заявленный производитель", max_length=160)
    part_no = models.CharField("исходный артикул", max_length=100)
    normalized_no = models.CharField("нормализованный артикул", max_length=200)
    name = models.CharField("исходное название", max_length=255)
    machine_text = models.CharField("исходная модель техники", max_length=160, blank=True)
    assembly_text = models.CharField("исходный узел", max_length=160, blank=True)
    position_text = models.CharField("позиция", max_length=64, blank=True)
    evidence_locator = models.CharField("место в источнике", max_length=255)
    first_seen_run = models.ForeignKey(
        IngestionRun, models.PROTECT, related_name="first_seen_parts", verbose_name="первый запуск"
    )
    last_seen_run = models.ForeignKey(
        IngestionRun,
        models.PROTECT,
        related_name="last_seen_parts",
        verbose_name="последний запуск",
    )
    drawings = models.ManyToManyField(IngestedDrawing, blank=True, verbose_name="материалы")
    state = models.CharField(
        "состояние", max_length=16, choices=State.choices, default=State.PENDING
    )
    mapped_manufacturer = models.ForeignKey(
        Manufacturer, models.PROTECT, null=True, blank=True, verbose_name="производитель каталога"
    )
    mapped_category = models.ForeignKey(
        Category, models.PROTECT, null=True, blank=True, verbose_name="категория каталога"
    )
    part = models.ForeignKey(
        Part, models.PROTECT, null=True, blank=True, verbose_name="деталь каталога"
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="проверил",
    )
    reviewed_at = models.DateTimeField("дата проверки", null=True, blank=True)
    review_note = models.CharField("обоснование решения", max_length=500, blank=True)

    class Meta:
        verbose_name = "кандидат в каталог"
        verbose_name_plural = "кандидаты в каталог"
        permissions = [("review_ingestedpart", "Может проверять кандидатов в каталог")]
        indexes = [
            models.Index(fields=["source", "external_key"], name="catalog_ingest_occurrence"),
            models.Index(fields=["state", "created_at"], name="catalog_ingest_moderation"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["source", "external_key", "payload_sha256"],
                name="catalog_ingest_part_revision",
            ),
            models.CheckConstraint(
                condition=Q(
                    external_key__regex=r"^[0-9a-f]{64}$", payload_sha256__regex=r"^[0-9a-f]{64}$"
                )
                & ~Q(page_url__regex=r"^\s*$")
                & ~Q(manufacturer_text__regex=r"^\s*$")
                & ~Q(part_no__regex=r"^\s*$")
                & ~Q(normalized_no__regex=r"^\s*$")
                & ~Q(name__regex=r"^\s*$")
                & ~Q(evidence_locator__regex=r"^\s*$"),
                name="catalog_ingest_part_evidence",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        state="APPLIED",
                        part__isnull=False,
                        mapped_manufacturer__isnull=False,
                        mapped_category__isnull=False,
                        reviewed_by__isnull=False,
                        reviewed_at__isnull=False,
                    )
                    & ~Q(review_note__regex=r"^\s*$")
                )
                | (
                    Q(
                        state="REJECTED",
                        part__isnull=True,
                        mapped_manufacturer__isnull=True,
                        mapped_category__isnull=True,
                        reviewed_by__isnull=False,
                        reviewed_at__isnull=False,
                    )
                    & ~Q(review_note__regex=r"^\s*$")
                )
                | Q(
                    state__in=("PENDING", "CONFLICT"),
                    part__isnull=True,
                    mapped_manufacturer__isnull=True,
                    mapped_category__isnull=True,
                    reviewed_by__isnull=True,
                    reviewed_at__isnull=True,
                    review_note="",
                ),
                name="catalog_ingest_part_review_state",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.part_no} — {self.name}"

    def clean(self) -> None:
        from .ingestion.http import IngestionError, canonicalize_url

        if (
            not normalize_name(self.manufacturer_text)
            or not self.normalized_no
            or (normalize_article(self.part_no) != self.normalized_no)
        ):
            raise ValidationError("Некорректный артикул или производитель.")
        try:
            if canonicalize_url(self.page_url) != self.page_url:
                raise ValidationError("Ожидается канонический URL страницы.")
        except IngestionError as exc:
            raise ValidationError(exc.message) from exc
        for field in ("first_seen_run", "last_seen_run"):
            if getattr(self, f"{field}_id") and getattr(self, field).source_id != self.source_id:
                raise ValidationError("Запуск должен относиться к источнику кандидата.")
        if self.pk and self.drawings.exclude(source_id=self.source_id).exists():
            raise ValidationError("Материалы должны относиться к источнику кандидата.")
