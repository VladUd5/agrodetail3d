import uuid

from django.conf import settings
from django.db import models

MAX_FILE_BYTES = 10 * 1024 * 1024


class FileAsset(models.Model):
    class Purpose(models.TextChoices):
        PHOTO = "photo", "Фото"
        DOCUMENT = "document", "Документ"

    class Visibility(models.TextChoices):
        PRIVATE = "private", "Приватный"

    class ScanStatus(models.TextChoices):
        QUARANTINED = "quarantined", "В карантине"
        VALIDATED = "validated", "Формат проверен"
        READY = "ready", "Готов"
        REJECTED = "rejected", "Отклонён"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    object_key = models.CharField(max_length=32, unique=True, editable=False)
    purpose = models.CharField(max_length=12, choices=Purpose.choices)
    content_type = models.CharField(max_length=16)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64, editable=False)
    visibility = models.CharField(
        max_length=10, choices=Visibility.choices, default=Visibility.PRIVATE, editable=False
    )
    scan_status = models.CharField(
        max_length=12, choices=ScanStatus.choices, default=ScanStatus.QUARANTINED
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(size__gt=0, size__lte=MAX_FILE_BYTES),
                name="file_asset_valid_size",
            ),
            models.CheckConstraint(
                condition=models.Q(visibility="private"), name="file_asset_private_only"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    scan_status__in=("quarantined", "validated", "ready", "rejected")
                ),
                name="file_asset_valid_status",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(purpose="photo", content_type__in=("image/png", "image/jpeg"))
                    | models.Q(purpose="document", content_type="application/pdf")
                ),
                name="file_asset_valid_purpose_type",
            ),
        ]
