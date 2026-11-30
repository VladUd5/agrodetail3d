from collections.abc import Collection
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.permissions import fleet_machines_for
from apps.catalog.models import Part
from apps.catalog.selectors import published_parts
from apps.files.models import FileAsset

from .models import Request, RequestAttachment

MAX_ATTACHMENTS = 10


def ready_assets_for(user: User) -> QuerySet[FileAsset]:
    if not user.is_active or user.pk is None:
        return FileAsset.objects.none()
    return FileAsset.objects.filter(
        owner=user,
        scan_status=FileAsset.ScanStatus.READY,
        visibility=FileAsset.Visibility.PRIVATE,
    ).order_by("-created_at", "pk")


def requests_for(user: User) -> QuerySet[Request]:
    if not user.is_active or user.pk is None:
        return Request.objects.none()
    return Request.objects.filter(customer=user).select_related("machine__machine_model", "part")


def validate_branch(draft: Request, assets: Collection[FileAsset]) -> None:
    errors = {}
    if draft.branch == Request.Branch.KNOWN and draft.part_id is None:
        errors["part"] = "Выберите известную деталь из каталога."
    elif draft.branch != Request.Branch.KNOWN and draft.part_id is not None:
        errors["part"] = "Деталь из каталога указывается только в сценарии известной детали."
    if len(assets) > MAX_ATTACHMENTS:
        errors["attachments"] = f"Можно прикрепить не больше {MAX_ATTACHMENTS} файлов."
    elif draft.branch == Request.Branch.DRAWING and not any(
        asset.purpose == FileAsset.Purpose.DOCUMENT for asset in assets
    ):
        errors["attachments"] = "Прикрепите готовый чертёж или экспорт CAD в PDF."
    if draft.deadline is not None and draft.deadline < timezone.localdate():
        errors["deadline"] = "Желаемый срок не может быть в прошлом."
    if errors:
        raise ValidationError(errors)


@transaction.atomic
def save_draft(user: User, draft: Request, asset_ids: Collection[UUID]) -> Request:
    if not user.is_active or user.pk is None or not draft._state.adding:
        raise PermissionError("An active customer and a new draft are required.")
    ids = set(asset_ids)
    if len(ids) > MAX_ATTACHMENTS:
        raise ValidationError(
            {"attachments": f"Можно прикрепить не больше {MAX_ATTACHMENTS} файлов."}
        )
    if (
        draft.machine_id is not None
        and not fleet_machines_for(user)
        .filter(pk=draft.machine_id)
        .select_for_update(of=("self",))
        .exists()
    ):
        raise ValidationError({"machine": "Выбранная машина больше недоступна."})
    draft.risk_level = Part.RiskLevel.UNKNOWN
    if draft.part_id is not None:
        part = published_parts().select_for_update().filter(pk=draft.part_id).first()
        if part is None:
            raise ValidationError({"part": "Выбранная деталь больше недоступна."})
        draft.risk_level = part.risk_level
    assets = list(ready_assets_for(user).filter(pk__in=ids).order_by("pk").select_for_update())
    if len(assets) != len(ids):
        raise ValidationError({"attachments": "Один или несколько файлов недоступны."})
    validate_branch(draft, assets)
    draft.customer = user
    draft.status = Request.Status.DRAFT
    draft.full_clean()
    draft.save(force_insert=True)
    RequestAttachment.objects.bulk_create(
        [RequestAttachment(request=draft, asset=asset) for asset in assets]
    )
    return draft
