from decimal import Decimal
from typing import ClassVar
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from apps.accounts.models import Organization
from apps.catalog.models import Part


class ReviewStatus(models.TextChoices):
    DRAFT = "draft", "Черновик"
    PENDING = "pending", "На проверке"
    VERIFIED = "verified", "Подтверждено"
    REJECTED = "rejected", "Отклонено"


class Reviewable(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    status = models.CharField(
        "статус проверки", max_length=8, choices=ReviewStatus.choices, default=ReviewStatus.DRAFT
    )
    revision = models.PositiveIntegerField(default=0, editable=False)
    review_note = models.TextField("комментарий модератора", max_length=2000, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        models.PROTECT,
        verbose_name="проверил",
        related_name="+",
        null=True,
        blank=True,
        editable=False,
    )
    reviewed_at = models.DateTimeField("проверено", null=True, blank=True, editable=False)
    created_at = models.DateTimeField("создано", auto_now_add=True)
    updated_at = models.DateTimeField("изменено", auto_now=True)

    class Meta:
        abstract = True
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(
                        status__in=[ReviewStatus.DRAFT, ReviewStatus.PENDING],
                        reviewed_by__isnull=True,
                        reviewed_at__isnull=True,
                    )
                    | Q(
                        status__in=[ReviewStatus.VERIFIED, ReviewStatus.REJECTED],
                        reviewed_by__isnull=False,
                        reviewed_at__isnull=False,
                    )
                ),
                name="market_%(class)s_review_metadata",
            ),
        ]

    def revise(self, status: ReviewStatus) -> None:
        self.status = status
        self.review_note = ""
        self.reviewed_at = None
        self.reviewed_by_id = None
        self.revision += 1


class ProviderProfile(Reviewable):
    class Kind(models.TextChoices):
        SELLER = "seller", "Продавец"
        WORKSHOP = "workshop", "Мастерская"

    organization = models.ForeignKey(
        Organization, models.PROTECT, verbose_name="организация", related_name="provider_profiles"
    )
    kind = models.CharField("вид профиля", max_length=8, choices=Kind.choices)
    display_name = models.CharField("название для каталога", max_length=160)
    location = models.CharField("населённый пункт", max_length=160)
    contacts = models.CharField("контакты для публикации", max_length=255)
    description = models.TextField("описание", max_length=2000, blank=True)

    class Meta(Reviewable.Meta):
        verbose_name = "профиль исполнителя"
        verbose_name_plural = "профили исполнителей"
        ordering = ("display_name", "pk")
        permissions = [("moderate_providerprofile", "Может рассматривать профили исполнителей")]
        constraints = [
            *Reviewable.Meta.constraints,
            models.UniqueConstraint(
                fields=("organization", "kind"), name="market_profile_org_kind"
            ),
            models.CheckConstraint(
                condition=Q(kind__in=("seller", "workshop")), name="market_profile_kind"
            ),
        ]

    def __str__(self) -> str:
        return self.display_name


class Equipment(Reviewable):
    class Technology(models.TextChoices):
        FDM = "fdm", "FDM"
        SLS = "sls", "SLS"
        MJF = "mjf", "MJF"
        METAL_AM = "metal_am", "Аддитивное производство металлом"
        TURNING = "turning", "Токарная обработка"
        MILLING = "milling", "Фрезерование"
        CASTING = "casting", "Литьё"
        CUTTING = "cutting", "Резка"
        WELDING = "welding", "Сварка"
        HARDFACING = "hardfacing", "Наплавка"
        REPAIR = "repair", "Ремонт"
        SCANNING = "scanning", "Сканирование"
        CAD = "cad", "Проектирование"

    profile = models.ForeignKey(
        ProviderProfile, models.CASCADE, verbose_name="профиль мастерской", related_name="equipment"
    )
    name = models.CharField("название оборудования", max_length=160)
    technology = models.CharField("технология", max_length=12, choices=Technology.choices)
    material = models.CharField("материал", max_length=120)
    max_x_mm = models.DecimalField(
        "рабочий размер X, мм", max_digits=12, decimal_places=3, null=True, blank=True
    )
    max_y_mm = models.DecimalField(
        "рабочий размер Y, мм", max_digits=12, decimal_places=3, null=True, blank=True
    )
    max_z_mm = models.DecimalField(
        "рабочий размер Z, мм", max_digits=12, decimal_places=3, null=True, blank=True
    )
    tolerance_mm = models.DecimalField(
        "заявленный допуск, мм", max_digits=12, decimal_places=6, null=True, blank=True
    )
    proof_reference = models.CharField(
        "реквизиты документа для модератора", max_length=500, blank=True
    )

    class Meta(Reviewable.Meta):
        verbose_name = "единица оборудования"
        verbose_name_plural = "оборудование"
        ordering = ("name", "pk")
        permissions = [("moderate_equipment", "Может рассматривать возможности оборудования")]
        constraints = [
            *Reviewable.Meta.constraints,
            models.CheckConstraint(
                condition=(
                    Q(max_x_mm__isnull=True, max_y_mm__isnull=True, max_z_mm__isnull=True)
                    | Q(max_x_mm__isnull=False, max_y_mm__isnull=False, max_z_mm__isnull=False)
                ),
                name="market_equipment_all_or_no_dimensions",
            ),
            models.CheckConstraint(
                condition=Q(max_x_mm__gt=0, max_y_mm__gt=0, max_z_mm__gt=0, tolerance_mm__gt=0),
                name="market_equipment_positive_measurements",
            ),
            models.CheckConstraint(
                condition=~Q(status=ReviewStatus.VERIFIED) | ~Q(proof_reference__regex=r"^\s*$"),
                name="market_equipment_verified_has_proof",
            ),
        ]

    def __str__(self) -> str:
        return self.name

    def clean(self) -> None:
        dimensions = (self.max_x_mm, self.max_y_mm, self.max_z_mm)
        if any(value is None for value in dimensions) and any(
            value is not None for value in dimensions
        ):
            raise ValidationError("Укажите все три рабочих размера или оставьте их неизвестными.")
        if any(value is not None and value <= 0 for value in (*dimensions, self.tolerance_mm)):
            raise ValidationError("Рабочие размеры и допуск должны быть больше нуля.")
        if self.profile_id and self.profile.kind != ProviderProfile.Kind.WORKSHOP:
            raise ValidationError("Оборудование можно привязать только к профилю мастерской.")


class Offer(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    profile = models.ForeignKey(ProviderProfile, models.PROTECT, verbose_name="профиль")
    currency = models.CharField("валюта", max_length=3, default="RUB", editable=False)
    description = models.TextField("описание", max_length=2000, blank=True)
    active = models.BooleanField("опубликовано", default=False)
    blocked = models.BooleanField("заблокировано", default=False)
    block_reason = models.TextField("причина блокировки", max_length=2000, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, related_name="+", null=True, editable=False
    )
    reviewed_at = models.DateTimeField("решение модератора", null=True, editable=False)
    created_at = models.DateTimeField("создано", auto_now_add=True)
    updated_at = models.DateTimeField("изменено", auto_now=True)

    class Meta:
        abstract = True
        constraints = [
            models.CheckConstraint(condition=Q(currency="RUB"), name="market_%(class)s_rub"),
            models.CheckConstraint(
                condition=Q(price_minor__gte=0, lead_time_days__gte=0),
                name="market_%(class)s_nonnegative",
            ),
            models.CheckConstraint(
                condition=~Q(blocked=True) | ~Q(block_reason__regex=r"^\s*$"),
                name="market_%(class)s_block_reason",
            ),
        ]

    def clean(self) -> None:
        if self.profile_id and self.profile.kind != self.provider_kind:
            raise ValidationError("Тип профиля не соответствует виду предложения.")
        if self.blocked and not self.block_reason.strip():
            raise ValidationError({"block_reason": "Укажите причину блокировки."})

    provider_kind: ClassVar[ProviderProfile.Kind]


class ProductOffer(Offer):
    provider_kind = ProviderProfile.Kind.SELLER

    part = models.ForeignKey(Part, models.PROTECT, verbose_name="деталь")
    seller_sku = models.CharField("артикул продавца", max_length=100, db_collation="C")
    price_minor = models.PositiveIntegerField("цена в копейках")
    stock = models.PositiveIntegerField("остаток, шт.")
    lead_time_days = models.PositiveIntegerField("готовность к отправке, дней")

    class Meta(Offer.Meta):
        verbose_name = "товарное предложение"
        verbose_name_plural = "товарные предложения"
        permissions = [("moderate_productoffer", "Может модерировать товарные предложения")]
        constraints = [
            *Offer.Meta.constraints,
            models.UniqueConstraint(
                fields=("profile", "seller_sku"), name="market_product_profile_sku"
            ),
            models.CheckConstraint(
                condition=Q(seller_sku__regex=r"^\S(?:.*\S)?$"), name="market_product_trimmed_sku"
            ),
        ]
        indexes = [
            models.Index(
                fields=("part", "price_minor", "id"),
                condition=Q(active=True, blocked=False),
                name="market_product_part_public",
            ),
            models.Index(
                fields=("profile", "price_minor", "id"),
                condition=Q(active=True, blocked=False),
                name="market_product_profile_public",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        self.seller_sku = self.seller_sku.strip()
        if (
            self._state.adding
            and self.part_id
            and (self.part.publication_state != Part.PublicationState.PUBLISHED)
        ):
            raise ValidationError({"part": "Выберите опубликованную деталь."})

    @property
    def price_rubles(self) -> Decimal | None:
        return Decimal(self.price_minor).scaleb(-2) if self.price_minor is not None else None

    def __str__(self) -> str:
        return self.seller_sku


class ServiceOffer(Offer):
    class PricingType(models.TextChoices):
        FIXED = "FIXED", "Фиксированная цена за услугу"
        FROM = "FROM", "От указанной суммы за услугу"
        HOURLY = "HOURLY", "Почасовая оплата"
        ON_REQUEST = "ON_REQUEST", "Цена по запросу"

    provider_kind = ProviderProfile.Kind.WORKSHOP

    service_code = models.CharField(
        "код услуги", max_length=100, null=True, blank=True, db_collation="C"
    )
    title = models.CharField("название", max_length=160)
    technology = models.CharField("технология", max_length=12, choices=Equipment.Technology.choices)
    material = models.CharField("материал", max_length=120, blank=True)
    pricing_type = models.CharField("тариф", max_length=10, choices=PricingType.choices)
    price_minor = models.PositiveIntegerField("цена в копейках", null=True, blank=True)
    lead_time_days = models.PositiveIntegerField("срок исполнения, дней", null=True, blank=True)
    limitations = models.TextField("ограничения", max_length=2000, blank=True)

    class Meta(Offer.Meta):
        verbose_name = "предложение услуги"
        verbose_name_plural = "предложения услуг"
        permissions = [("moderate_serviceoffer", "Может модерировать предложения услуг")]
        constraints = [
            *Offer.Meta.constraints,
            models.UniqueConstraint(
                fields=("profile", "service_code"), name="market_service_profile_code"
            ),
            models.CheckConstraint(
                condition=Q(service_code__isnull=True) | Q(service_code__regex=r"^\S(?:.*\S)?$"),
                name="market_service_trimmed_code",
            ),
            models.CheckConstraint(
                condition=(
                    Q(pricing_type="ON_REQUEST", price_minor__isnull=True)
                    | Q(pricing_type__in=("FIXED", "FROM", "HOURLY"), price_minor__isnull=False)
                ),
                name="market_service_tariff_price",
            ),
            models.CheckConstraint(
                condition=Q(technology__in=Equipment.Technology.values),
                name="market_service_technology",
            ),
            models.CheckConstraint(
                condition=Q(title__regex=r"^\S(?:.*\S)?$"), name="market_service_trimmed_title"
            ),
        ]
        indexes = [
            models.Index(
                fields=("profile", "title", "id"),
                condition=Q(active=True, blocked=False),
                name="market_service_profile_public",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        self.title = self.title.strip()
        self.service_code = (self.service_code or "").strip() or None

    @property
    def price_rubles(self) -> Decimal | None:
        return Decimal(self.price_minor).scaleb(-2) if self.price_minor is not None else None

    def __str__(self) -> str:
        return self.title


class ImportBatch(models.Model):
    class Kind(models.TextChoices):
        PRODUCT = "product", "Товары"
        SERVICE = "service", "Услуги"

    class FileFormat(models.TextChoices):
        CSV = "csv", "CSV"
        XLSX = "xlsx", "XLSX"

    class Status(models.TextChoices):
        INVALID = "INVALID", "Файл содержит ошибки"
        READY = "READY", "Готов к подтверждению"
        APPLIED = "APPLIED", "Импорт завершён"
        STALE = "STALE", "Предпросмотр устарел"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    uploader = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT)
    profile = models.ForeignKey(ProviderProfile, models.PROTECT)
    kind = models.CharField(max_length=7, choices=Kind.choices)
    file_format = models.CharField(max_length=4, choices=FileFormat.choices)
    file_sha256 = models.CharField(max_length=64)
    status = models.CharField(max_length=7, choices=Status.choices)
    row_count = models.PositiveIntegerField(default=0)
    create_count = models.PositiveIntegerField(default=0)
    update_count = models.PositiveIntegerField(default=0)
    unchanged_count = models.PositiveIntegerField(default=0)
    error_count = models.PositiveIntegerField(default=0)
    payload = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=("uploader", "profile", "-created_at"))]
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    kind__in=("product", "service"),
                    file_format__in=("csv", "xlsx"),
                    status__in=("INVALID", "READY", "APPLIED", "STALE"),
                    file_sha256__regex=r"^[0-9a-f]{64}$",
                ),
                name="market_import_batch_values",
            ),
            models.CheckConstraint(
                condition=Q(status="APPLIED", applied_at__isnull=False)
                | (~Q(status="APPLIED") & Q(applied_at__isnull=True)),
                name="market_import_batch_applied_at",
            ),
            models.CheckConstraint(
                condition=Q(status__in=("INVALID", "STALE"), error_count__gt=0)
                | Q(
                    status__in=("READY", "APPLIED"),
                    row_count__gt=0,
                    error_count=0,
                    row_count=models.F("create_count")
                    + models.F("update_count")
                    + models.F("unchanged_count"),
                ),
                name="market_import_batch_counts",
            ),
            models.CheckConstraint(
                condition=Q(status="READY") | Q(payload=[]),
                name="market_import_batch_payload",
            ),
        ]

    def clean(self) -> None:
        kinds: dict[str, ProviderProfile.Kind] = {
            self.Kind.PRODUCT: ProviderProfile.Kind.SELLER,
            self.Kind.SERVICE: ProviderProfile.Kind.WORKSHOP,
        }
        if self.profile_id and kinds.get(self.kind) != self.profile.kind:
            raise ValidationError({"profile": "Тип профиля не соответствует виду импорта."})


class ImportRowError(models.Model):
    batch = models.ForeignKey(ImportBatch, models.CASCADE, related_name="errors")
    row_number = models.PositiveIntegerField()
    column = models.CharField(max_length=64, blank=True)
    code = models.CharField(max_length=64)
    message = models.CharField(max_length=500)

    class Meta:
        ordering = ("row_number", "column", "pk")
        indexes = [models.Index(fields=("batch", "row_number", "column"))]
