import os
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from stat import S_ISREG
from typing import BinaryIO
from uuid import UUID, uuid4

from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.db import connection, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.ingestion.http import IngestionError, verify_asset

from .models import MAX_FILE_BYTES, FileAsset

_ALLOWED: dict[str, dict[str, tuple[set[str], bytes]]] = {
    FileAsset.Purpose.PHOTO: {
        "image/png": ({".png"}, b"\x00\x00\x00\x00IEND\xaeB`\x82"),
        "image/jpeg": ({".jpg", ".jpeg"}, b"\xff\xd9"),
    },
    FileAsset.Purpose.DOCUMENT: {"application/pdf": ({".pdf"}, b"%%EOF")},
}
_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "application/pdf": "pdf"}
# Dedicated PostgreSQL transaction lock for the shared private storage budget.
_UPLOAD_ADMISSION_LOCK = 0x4147524F46494C45


class InvalidAsset(ValueError):
    pass


class AssetTooLarge(InvalidAsset):
    pass


class AssetQuotaExceeded(InvalidAsset):
    pass


class AssetRateExceeded(InvalidAsset):
    pass


def _admit_upload(owner: User, size: int) -> None:
    # All writes hold this lock through commit so concurrent requests cannot all
    # accept against the same remaining capacity. Every asset state counts.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_UPLOAD_ADMISSION_LOCK])
    mine = Q(owner=owner)
    recent = Q(created_at__gte=timezone.now() - timedelta(minutes=1))
    usage = FileAsset.objects.aggregate(
        total_count=Count("pk"),
        total_bytes=Sum("size", default=0),
        owner_count=Count("pk", filter=mine),
        owner_bytes=Sum("size", filter=mine, default=0),
        owner_recent=Count("pk", filter=mine & recent),
    )
    if (
        usage["total_count"] >= settings.FILE_ASSET_TOTAL_MAX_COUNT
        or usage["total_bytes"] + size > settings.FILE_ASSET_TOTAL_MAX_BYTES
        or usage["owner_count"] >= settings.FILE_ASSET_OWNER_MAX_COUNT
        or usage["owner_bytes"] + size > settings.FILE_ASSET_OWNER_MAX_BYTES
    ):
        raise AssetQuotaExceeded("Достигнут лимит приватного хранилища.")
    if usage["owner_recent"] >= settings.FILE_ASSET_OWNER_UPLOADS_PER_MINUTE:
        raise AssetRateExceeded("Слишком много загрузок. Повторите через минуту.")


def _private_root() -> Path:
    root = Path(settings.FILE_ASSET_PRIVATE_ROOT).resolve()
    public_roots = [settings.STATIC_ROOT, *settings.STATICFILES_DIRS, settings.MEDIA_ROOT]
    for public_root in filter(None, public_roots):
        public = Path(str(public_root)).resolve()
        if root.is_relative_to(public) or public.is_relative_to(root):
            raise OSError("Private asset storage overlaps with a public root.")
    return root


def _validate_content(data: bytes, content_type: str, ending: bytes) -> None:
    try:
        verify_asset(data, content_type)
    except IngestionError as exc:
        raise InvalidAsset("Содержимое не соответствует заявленному формату.") from exc
    end = data.rstrip(b"\r\n\t ") if content_type == "application/pdf" else data
    if not end.endswith(ending) or len(end) <= len(ending) + 8:
        raise InvalidAsset("Файл повреждён или загружен не полностью.")


def create_asset(owner: User, purpose: str, upload: UploadedFile) -> FileAsset:
    if not owner.is_active or owner.pk is None:
        raise PermissionError("An active file owner is required.")
    if upload.size is not None and upload.size > MAX_FILE_BYTES:
        raise AssetTooLarge("Размер файла не должен превышать 10 МБ.")
    content_type = upload.content_type or ""
    file_format = _ALLOWED.get(purpose, {}).get(content_type)
    if file_format is None or Path(upload.name or "").suffix.lower() not in file_format[0]:
        raise InvalidAsset("Для фото разрешены PNG и JPEG, для документа — PDF.")
    data = upload.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise AssetTooLarge("Размер файла не должен превышать 10 МБ.")
    if not data:
        raise InvalidAsset("Файл пуст.")

    asset_id = uuid4()
    root = _private_root()
    # Reject invalid input without creating any object on disk.
    _validate_content(data, content_type, file_format[1])
    path = root / asset_id.hex
    created = False
    try:
        with transaction.atomic(durable=True):
            _admit_upload(owner, len(data))
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            asset = FileAsset.objects.create(
                id=asset_id,
                owner=owner,
                object_key=asset_id.hex,
                purpose=purpose,
                content_type=content_type,
                size=len(data),
                sha256=sha256(data).hexdigest(),
            )
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            with os.fdopen(descriptor, "wb") as target:
                target.write(data)
            # The only checks in this stage are size and file-format checks;
            # READY is private delivery eligibility, not an antivirus verdict.
            asset.scan_status = FileAsset.ScanStatus.READY
            asset.save(update_fields=["scan_status"])
    except BaseException:
        if created:
            path.unlink(missing_ok=True)
        raise
    return asset


def owned_asset(owner: User, asset_id: UUID) -> FileAsset | None:
    if not owner.is_active or owner.pk is None:
        return None
    return FileAsset.objects.filter(
        pk=asset_id, owner=owner, visibility=FileAsset.Visibility.PRIVATE
    ).first()


def open_asset(asset: FileAsset) -> tuple[BinaryIO, str]:
    if asset.object_key != asset.pk.hex or asset.scan_status != FileAsset.ScanStatus.READY:
        raise FileNotFoundError
    root = _private_root()
    fd = os.open(root / asset.object_key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        stored = os.fstat(fd)
        if not S_ISREG(stored.st_mode) or stored.st_size != asset.size:
            raise FileNotFoundError
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    return stream, f"file.{_EXTENSIONS[asset.content_type]}"
