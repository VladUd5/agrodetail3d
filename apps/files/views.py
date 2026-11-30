from uuid import UUID, uuid4

from django.conf import settings
from django.core import signing
from django.core.exceptions import RequestDataTooBig, TooManyFieldsSent, TooManyFilesSent
from django.core.files.uploadhandler import FileUploadHandler, StopUpload
from django.http import FileResponse, HttpRequest, HttpResponse, HttpResponseBase, JsonResponse
from django.http.multipartparser import MultiPartParserError
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_POST, require_safe

from apps.accounts.models import User

from .models import MAX_FILE_BYTES, FileAsset
from .services import (
    AssetQuotaExceeded,
    AssetRateExceeded,
    AssetTooLarge,
    InvalidAsset,
    create_asset,
    open_asset,
    owned_asset,
)

_TOKEN_SALT = "agrodetail3d.files.download"


class UploadLimit(FileUploadHandler):
    exceeded = False
    bytes_received = 0

    def receive_data_chunk(self, raw_data: bytes, start: int) -> bytes:
        self.bytes_received += len(raw_data)
        if self.bytes_received > MAX_FILE_BYTES:
            self.exceeded = True
            raise StopUpload(connection_reset=True)
        return raw_data

    def file_complete(self, file_size: int) -> None:
        return None


def _error(code: str, message: str, status: int) -> JsonResponse:
    return JsonResponse(
        {"code": code, "message": message, "field_errors": {}, "request_id": uuid4().hex},
        status=status,
    )


def _not_found() -> JsonResponse:
    return _error("not_found", "Файл не найден.", 404)


def _token_subject(asset: FileAsset) -> list[str]:
    return [str(asset.pk), str(asset.owner_id)]


def asset_download_url(asset: FileAsset) -> str:
    """Make a short-lived link for an already authorized ready asset."""
    token = signing.dumps(_token_subject(asset), salt=_TOKEN_SALT)
    return reverse("files:download", args=[asset.pk], query={"token": token})


def _metadata(asset: FileAsset) -> dict[str, str | int]:
    data: dict[str, str | int] = {
        "id": str(asset.pk),
        "purpose": asset.purpose,
        "content_type": asset.content_type,
        "size": asset.size,
        "status": asset.scan_status,
    }
    if asset.scan_status == FileAsset.ScanStatus.READY:
        data["download_url"] = asset_download_url(asset)
    return data


@csrf_protect
def _upload(request: HttpRequest, owner: User, limit: UploadLimit) -> JsonResponse:
    uploads = request.FILES
    if limit.exceeded:
        raise AssetTooLarge("Размер файла не должен превышать 10 МБ.")
    files = uploads.getlist("file")
    if list(uploads) != ["file"] or len(files) != 1:
        raise InvalidAsset("Выберите один файл.")
    if len(request.POST.getlist("purpose")) != 1:
        raise InvalidAsset("Укажите назначение файла.")
    return JsonResponse(
        _metadata(create_asset(owner, request.POST["purpose"], files[0])), status=201
    )


@csrf_exempt  # Install the upload limit before CSRF parses POST; _upload enforces CSRF.
@never_cache
@require_POST
def upload(request: HttpRequest) -> HttpResponse:
    owner = request.user
    if not isinstance(owner, User) or not owner.is_active:
        return _error("authentication_required", "Войдите в аккаунт.", 401)
    if request.content_type != "multipart/form-data":
        return _error("invalid_upload", "Ожидается форма с файлом.", 400)
    limit = UploadLimit()
    request.upload_handlers = [limit, *request.upload_handlers]
    try:
        if int(request.META.get("CONTENT_LENGTH") or 0) > MAX_FILE_BYTES + 64 * 1024:
            raise AssetTooLarge("Размер файла не должен превышать 10 МБ.")
        return _upload(request, owner, limit)
    except (AssetTooLarge, RequestDataTooBig):
        return _error("file_too_large", "Размер файла не должен превышать 10 МБ.", 413)
    except AssetQuotaExceeded as exc:
        return _error("storage_quota_exceeded", str(exc), 409)
    except AssetRateExceeded as exc:
        response = _error("upload_rate_exceeded", str(exc), 429)
        response["Retry-After"] = "60"
        return response
    except InvalidAsset as exc:
        return _error("invalid_upload", str(exc), 400)
    except (ValueError, MultiPartParserError, TooManyFieldsSent, TooManyFilesSent):
        return _error("invalid_upload", "Не удалось прочитать форму с файлом.", 400)
    except OSError:
        return _error("storage_unavailable", "Хранилище временно недоступно.", 503)


@never_cache
@require_safe
def detail(request: HttpRequest, asset_id: UUID) -> HttpResponse:
    owner = request.user
    asset = owned_asset(owner, asset_id) if isinstance(owner, User) else None
    return JsonResponse(_metadata(asset)) if asset else _not_found()


@never_cache
@require_safe
def download(request: HttpRequest, asset_id: UUID) -> HttpResponseBase:
    owner = request.user
    if not isinstance(owner, User) or not owner.is_active:
        return _not_found()
    token = request.GET.get("token", "")
    if not 0 < len(token) <= 512:
        return _not_found()
    try:
        subject = signing.loads(token, salt=_TOKEN_SALT, max_age=settings.FILE_ASSET_LINK_SECONDS)
    except signing.BadSignature:
        return _not_found()
    if subject != [str(asset_id), str(owner.pk)]:
        return _not_found()

    asset = owned_asset(owner, asset_id)
    if asset is None:
        return _not_found()
    try:
        stream, filename = open_asset(asset)
    except OSError:
        return _not_found()
    response = FileResponse(
        stream, as_attachment=True, filename=filename, content_type=asset.content_type
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "sandbox; default-src 'none'"
    response["Referrer-Policy"] = "no-referrer"
    return response
