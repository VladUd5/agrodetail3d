from uuid import uuid4

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models

from apps.catalog.models import Part


class Request(models.Model):
    class Branch(models.TextChoices):
        UNKNOWN = "unknown", "Неизвестная деталь"
        KNOWN = "known", "Известная деталь из каталога"
        DRAWING = "drawing", "Готовый чертёж"

    class Status(models.TextChoices):
        DRAFT = "draft", "Черновик"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="customer_requests"
    )
    branch = models.CharField("Сценарий", max_length=12, choices=Branch.choices)
    machine = models.ForeignKey(
        "accounts.MachineInstance",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name="Машина из моего парка",
    )
    part = models.ForeignKey(
        "catalog.Part",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name="Деталь из каталога",
    )
    description = models.TextField("Описание", max_length=4000)
    quantity = models.PositiveIntegerField("Количество", validators=[MinValueValidator(1)])
    deadline = models.DateField("Желаемый срок", null=True, blank=True)
    region = models.CharField("Регион", max_length=100)
    risk_level = models.CharField(
        max_length=16,
        choices=Part.RiskLevel.choices,
        default=Part.RiskLevel.UNKNOWN,
        editable=False,
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gt=0), name="request_quantity_gt_0"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(branch="known", part__isnull=False)
                    | models.Q(branch__in=("unknown", "drawing"), part__isnull=True)
                ),
                name="request_part_matches_branch",
            ),
            models.CheckConstraint(
                condition=models.Q(status="draft"),
                name="request_valid_status",
            ),
        ]


class RequestAttachment(models.Model):
    request = models.ForeignKey(Request, on_delete=models.CASCADE, related_name="attachments")
    asset = models.ForeignKey("files.FileAsset", on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["request", "asset"], name="request_unique_attachment"),
        ]
