from decimal import Decimal
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .forms import ImportUploadForm
from .import_parsers import PRODUCT_HEADERS, SERVICE_HEADERS
from .import_services import (
    MODELS,
    ImportConflict,
    Value,
    confirm_import,
    preview_import,
    scoped_batches,
)
from .models import Equipment, ImportBatch, ServiceOffer
from .offer_selectors import manageable_profiles
from .views import private_response

FIELD_LABELS = {
    "seller_sku": "Артикул продавца",
    "part_id": "UUID детали",
    "price_minor": "Цена, ₽",
    "stock": "Остаток, шт.",
    "lead_time_days": "Срок, дней",
    "description": "Описание",
    "service_code": "Код услуги",
    "title": "Название",
    "technology": "Технология",
    "material": "Материал",
    "pricing_type": "Тариф",
    "limitations": "Ограничения",
}
ACTION_LABELS = {"create": "Создать черновик", "update": "Обновить", "unchanged": "Без изменений"}


def _kind(product: bool) -> ImportBatch.Kind:
    return ImportBatch.Kind.PRODUCT if product else ImportBatch.Kind.SERVICE


def _display(field: str, value: Value) -> Value | Decimal:
    if value is None or value == "":
        return "—"
    if field == "price_minor":
        return Decimal(value).scaleb(-2)
    return value


@private_response
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def import_upload(request: HttpRequest, *, product: bool) -> HttpResponse:
    kind = _kind(product)
    profiles = manageable_profiles(request.user, MODELS[kind].provider_kind)
    if not profiles.exists():
        raise Http404
    if request.method == "POST":
        form = ImportUploadForm(request.POST, request.FILES, profiles=profiles)
        if form.is_valid():
            try:
                batch = preview_import(
                    request.user, form.cleaned_data["profile"], kind, form.cleaned_data["file"]
                )
            except ValidationError as exc:
                form.add_error("file", exc)
            else:
                return redirect(f"marketplace:{kind}-import-preview", pk=batch.pk)
        elif form.has_error("profile", "invalid_choice"):
            raise Http404
    else:
        form = ImportUploadForm(profiles=profiles)

    return render(
        request,
        "marketplace/import_upload.html",
        {
            "form": form,
            "product": product,
            "headers": ",".join(PRODUCT_HEADERS if product else SERVICE_HEADERS),
            "example": (
                "000A,00000000-0000-0000-0000-000000000000,10.05,0,2,Демо"
                if product
                else "000A,Демо: обработка,turning,Сталь,FIXED,10.05,2,,"
            ),
            "technology_choices": Equipment.Technology.choices,
            "tariff_choices": ServiceOffer.PricingType.choices,
            "offers_url": reverse(f"marketplace:{kind}-list"),
        },
    )


def _preview_response(
    request: HttpRequest, batch: ImportBatch, *, status: int = 200
) -> HttpResponse:
    batch_status = batch.status
    expired = batch_status == ImportBatch.Status.READY and batch.expires_at <= timezone.now()
    ready = batch_status == ImportBatch.Status.READY and not expired and batch.error_count == 0
    page = Paginator(batch.payload if ready else [], 20).get_page(request.GET.get("page"))
    rows = []
    for row in page:
        previous = row["previous"]
        rows.append(
            {
                "number": row["number"],
                "action": ACTION_LABELS[row["action"]],
                "fields": [
                    {
                        "label": FIELD_LABELS[field],
                        "value": _display(field, row["values"][field]),
                        "changed": field in previous,
                        "old": _display(field, previous.get(field)),
                    }
                    for field in FIELD_LABELS
                    if field in row["values"]
                ],
            }
        )
    error_page = Paginator(batch.errors.all(), 50).get_page(request.GET.get("errors"))
    return render(
        request,
        "marketplace/import_preview.html",
        {
            "batch": batch,
            "expired": expired,
            "ready": ready,
            "applied": batch_status == ImportBatch.Status.APPLIED,
            "page": page,
            "rows": rows,
            "error_page": error_page,
            "upload_url": reverse(f"marketplace:{batch.kind}-import"),
            "offers_url": reverse(f"marketplace:{batch.kind}-list"),
            "confirm_url": reverse(f"marketplace:{batch.kind}-import-confirm", args=[batch.pk]),
        },
        status=status,
    )


@private_response
@login_required
@require_safe
def import_preview(request: HttpRequest, pk: UUID, *, product: bool) -> HttpResponse:
    batch = get_object_or_404(scoped_batches(request.user, _kind(product)), pk=pk)
    return _preview_response(request, batch)


@private_response
@login_required
@require_POST
def import_confirm(request: HttpRequest, pk: UUID, *, product: bool) -> HttpResponse:
    kind = _kind(product)
    try:
        confirm_import(request.user, pk, kind)
    except ImportConflict as exc:
        return _preview_response(request, exc.batch, status=409)
    return redirect(f"marketplace:{kind}-import-preview", pk=pk)
