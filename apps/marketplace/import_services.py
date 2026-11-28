import hashlib
import json
import re
from collections import Counter
from datetime import timedelta
from typing import Literal, TypedDict, cast
from uuid import UUID

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import Field, QuerySet
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from apps.accounts.models import Membership, User
from apps.catalog.models import Part
from apps.catalog.selectors import published_parts

from .import_parsers import Diagnostic, ParsedRow, parse_import_file
from .models import ImportBatch, ImportRowError, ProductOffer, ProviderProfile, ServiceOffer
from .offer_selectors import manageable_profiles
from .offer_services import MAX_PRICE_MINOR, _lock_managed_profile, rubles_to_minor, save_offer

MODELS: dict[str, type[ProductOffer] | type[ServiceOffer]] = {
    ImportBatch.Kind.PRODUCT: ProductOffer,
    ImportBatch.Kind.SERVICE: ServiceOffer,
}
KEY_FIELDS: dict[str, str] = {
    ImportBatch.Kind.PRODUCT: "seller_sku",
    ImportBatch.Kind.SERVICE: "service_code",
}
PRODUCT_FIELDS = ("seller_sku", "part_id", "price_minor", "stock", "lead_time_days", "description")
SERVICE_FIELDS = (
    "service_code",
    "title",
    "technology",
    "material",
    "pricing_type",
    "price_minor",
    "lead_time_days",
    "description",
    "limitations",
)
BUSINESS_FIELDS: dict[str, tuple[str, ...]] = {
    ImportBatch.Kind.PRODUCT: PRODUCT_FIELDS,
    ImportBatch.Kind.SERVICE: SERVICE_FIELDS,
}
FREE_TEXT_FIELDS = {"material", "description", "limitations"}
GENERIC_PART_ERROR = "Укажите UUID опубликованной детали."
IMPORT_LIFETIME = timedelta(hours=24)
type Actor = User | AnonymousUser
type Record = ProductOffer | ServiceOffer
type Value = str | int | None
type Action = Literal["create", "update", "unchanged"]


class ImportConflict(Exception):
    def __init__(self, batch: ImportBatch):
        self.batch = batch


class PlannedRow(TypedDict):
    number: int
    values: dict[str, Value]
    action: Action
    previous: dict[str, Value]
    target: str | None
    fingerprint: str | None


def scoped_batches(user: Actor, kind: str) -> QuerySet[ImportBatch]:
    return ImportBatch.objects.filter(
        uploader_id=user.pk,
        kind=kind,
        profile__in=manageable_profiles(user, MODELS[kind].provider_kind),
    )


def _offers(profile: ProviderProfile, kind: str) -> QuerySet[Record]:
    if kind == ImportBatch.Kind.PRODUCT:
        return ProductOffer.objects.filter(profile=profile)
    return ServiceOffer.objects.filter(profile=profile)


def _part_id(raw: str) -> UUID | None:
    try:
        pk = UUID(raw)
    except ValueError:
        return None
    return pk if str(pk) == raw.lower() else None


def _part_ids(rows: list[ParsedRow]) -> set[UUID]:
    return {pk for row in rows if (pk := _part_id(row.values.get("part_id", "").strip()))}


def _integer(raw: str, *, optional: bool) -> int | None:
    if optional and not raw:
        return None
    if not raw:
        raise ValidationError("Укажите целое число.", code="required")
    if len(raw) > 32 or not re.fullmatch(r"[0-9]+", raw) or int(raw) > MAX_PRICE_MINOR:
        raise ValidationError("Введите целое число от 0 до 2 147 483 647.", code="integer")
    return int(raw)


def _price(raw: str, tariff: str | None) -> int | None:
    if tariff == ServiceOffer.PricingType.ON_REQUEST:
        if raw:
            raise ValidationError(
                "Для цены по запросу оставьте поле пустым.", code="unexpected_price"
            )
        return None
    if not raw:
        raise ValidationError("Укажите цену.", code="required")
    return rubles_to_minor(raw)


def _business_values(kind: str, offer: Record) -> dict[str, Value]:
    return {
        field: str(value) if isinstance(value := getattr(offer, field), UUID) else value
        for field in BUSINESS_FIELDS[kind]
    }


def _fingerprint(offer: Record, values: dict[str, Value]) -> str:
    state = {
        **values,
        "id": str(offer.pk),
        "profile_id": str(offer.profile_id),
        "currency": offer.currency,
        "active": offer.active,
        "blocked": offer.blocked,
        "block_reason": offer.block_reason,
        "reviewed_by_id": offer.reviewed_by_id,
        "reviewed_at": offer.reviewed_at,
        "updated_at": offer.updated_at,
    }
    return hashlib.sha256(json.dumps(state, sort_keys=True, default=str).encode()).hexdigest()


def _validate_values(
    row: ParsedRow,
    kind: str,
    profile: ProviderProfile,
    parts: dict[UUID, Part],
    current: Record | None,
) -> tuple[dict[str, Value], list[Diagnostic]]:
    values: dict[str, Value] = {}
    errors: list[Diagnostic] = []
    model = MODELS[kind]
    product = kind == ImportBatch.Kind.PRODUCT
    candidate = model(profile=profile)
    tariff = row.values.get("pricing_type", "").strip() if not product else None
    for name in BUSINESS_FIELDS[kind]:
        column = "price_rubles" if name == "price_minor" else name
        raw = row.values[column]
        normalized = raw.strip()
        if name not in FREE_TEXT_FIELDS or not normalized:
            raw = normalized
        try:
            if name == "part_id":
                pk = _part_id(raw)
                if pk is None or pk not in parts:
                    raise ValidationError(GENERIC_PART_ERROR, code="invalid_part")
                if isinstance(current, ProductOffer) and current.part_id != pk:
                    raise ValidationError(
                        "Этот артикул уже относится к другой детали.", code="different_part"
                    )
                assert isinstance(candidate, ProductOffer)
                candidate.part = parts[pk]
                values[name] = str(pk)
                continue

            value: Value = raw
            if name == "price_minor":
                value = _price(raw, tariff)
            elif name in ("stock", "lead_time_days"):
                value = _integer(raw, optional=not product)
            elif not raw and name == KEY_FIELDS[kind]:
                raise ValidationError("Укажите ключ предложения.", code="required")
            field = cast(Field, model._meta.get_field(name))
            values[name] = field.clean(value, candidate)
        except ValidationError as exc:
            code = exc.error_list[0].code or "invalid"
            # Django's default invalid-choice message interpolates the uploaded cell.
            message = (
                "Выберите код из списка допустимых значений."
                if code == "invalid_choice"
                else exc.messages[0]
            )
            errors.append(Diagnostic(row.number, column, code, message))
    if not errors:
        for name, value in values.items():
            if name != "part_id":
                setattr(candidate, name, value)
        candidate.clean()
    return values, errors


def _plan(
    rows: list[ParsedRow],
    kind: str,
    profile: ProviderProfile,
    current: dict[str, Record],
    parts: dict[UUID, Part],
    errors: list[Diagnostic],
) -> list[PlannedRow]:
    key_field = KEY_FIELDS[kind]
    keys = Counter(row.values[key_field].strip() for row in rows)
    planned: list[PlannedRow] = []
    for row in rows:
        key = row.values[key_field].strip()
        existing = current.get(key)
        values, row_errors = _validate_values(row, kind, profile, parts, existing)
        if key and keys[key] > 1:
            row_errors.append(
                Diagnostic(row.number, key_field, "duplicate_key", "Ключ повторяется в файле.")
            )
        errors.extend(row_errors)
        if row_errors:
            continue
        before = _business_values(kind, existing) if existing is not None else {}
        changed = {field: old for field, old in before.items() if old != values[field]}
        action: Action = "create" if existing is None else "update" if changed else "unchanged"
        planned.append(
            PlannedRow(
                number=row.number,
                values=values,
                action=action,
                previous=changed,
                target=str(existing.pk) if existing else None,
                fingerprint=_fingerprint(existing, before) if existing else None,
            )
        )
    return planned


def _matching_offers(profile: ProviderProfile, kind: str, keys: set[str]) -> dict[str, Record]:
    field = KEY_FIELDS[kind]
    return {
        getattr(offer, field): offer
        for offer in _offers(profile, kind).filter(**{f"{field}__in": keys})
    }


def _write_diagnostics(batch: ImportBatch, errors: list[Diagnostic]) -> None:
    ImportRowError.objects.bulk_create(
        ImportRowError(
            batch=batch,
            row_number=error.row_number,
            column=error.column,
            code=error.code,
            message=error.message,
        )
        for error in errors
    )


def _lock_access(user: Actor, kind: str, profile: ProviderProfile) -> ProviderProfile:
    if not isinstance(user, User):
        raise Http404
    candidate = MODELS[kind](profile=profile)
    locked = _lock_managed_profile(user, candidate)
    # Hold the access records until commit, so a concurrent revocation is serialized.
    if not User.objects.select_for_update(no_key=True).filter(pk=user.pk, is_active=True).first():
        raise Http404
    if (
        not Membership.objects.select_for_update(no_key=True)
        .filter(
            user_id=user.pk,
            organization_id=locked.organization_id,
            role=candidate.provider_kind,
            status=Membership.Status.ACTIVE,
        )
        .first()
    ):
        raise Http404
    return locked


def preview_import(
    user: Actor, profile: ProviderProfile, kind: str, upload: UploadedFile
) -> ImportBatch:
    if not isinstance(user, User):
        raise Http404
    scope = manageable_profiles(user, MODELS[kind].provider_kind)
    profile = get_object_or_404(scope, pk=profile.pk)
    parsed = parse_import_file(upload, kind)
    if not parsed.file_format or not parsed.file_sha256:
        raise ValidationError([diagnostic.message for diagnostic in parsed.errors])

    with transaction.atomic():
        profile = _lock_access(user, kind, profile)
        keys = {row.values[KEY_FIELDS[kind]].strip() for row in parsed.rows}
        current = _matching_offers(profile, kind, keys)
        parts = published_parts().in_bulk(_part_ids(parsed.rows))
        row_errors: list[Diagnostic] = []
        planned = _plan(parsed.rows, kind, profile, current, parts, row_errors)
        for error in row_errors:
            parsed.add_error(error.row_number, error.column, error.code, error.message)
        errors = parsed.errors
        counts = Counter(row["action"] for row in planned)
        batch = ImportBatch(
            uploader_id=user.pk,
            profile=profile,
            kind=kind,
            file_format=parsed.file_format,
            file_sha256=parsed.file_sha256,
            status=ImportBatch.Status.INVALID if errors else ImportBatch.Status.READY,
            row_count=parsed.row_count,
            create_count=counts["create"],
            update_count=counts["update"],
            unchanged_count=counts["unchanged"],
            error_count=len(errors),
            payload=[] if errors else planned,
            expires_at=timezone.now() + IMPORT_LIFETIME,
        )
        batch.clean()
        batch.save()
        _write_diagnostics(batch, errors)
    return batch


def _as_input(row: PlannedRow) -> ParsedRow:
    # Revalidate the stored canonical values, never the original upload or POST data.
    values = {key: "" if value is None else str(value) for key, value in row["values"].items()}
    cents = row["values"]["price_minor"]
    values["price_rubles"] = "" if cents is None else f"{int(cents) // 100}.{int(cents) % 100:02d}"
    del values["price_minor"]
    return ParsedRow(row["number"], values)


def _apply(
    user: Actor,
    profile: ProviderProfile,
    kind: str,
    planned: list[PlannedRow],
    current: dict[str, Record],
) -> None:
    model = MODELS[kind]
    for row in planned:
        if row["action"] == "unchanged":
            continue
        values = row["values"]
        existing = current.get(str(values[KEY_FIELDS[kind]]))
        offer = existing if existing is not None else model(profile=profile)
        previous_part_id = existing.part_id if isinstance(existing, ProductOffer) else None
        for field, value in values.items():
            setattr(offer, field, UUID(str(value)) if field == "part_id" else value)
        save_offer(user, offer, previous_part_id=previous_part_id)


def _confirm(user: Actor, batch_id: UUID, kind: str) -> tuple[ImportBatch, bool]:
    with transaction.atomic():
        batch = get_object_or_404(scoped_batches(user, kind).select_for_update(), pk=batch_id)
        # Access may have changed while the batch lock was waiting.
        if not scoped_batches(user, kind).filter(pk=batch_id).exists():
            raise Http404
        if batch.status == ImportBatch.Status.APPLIED:
            return batch, True
        if batch.status != ImportBatch.Status.READY or batch.expires_at <= timezone.now():
            return batch, False

        planned: list[PlannedRow] = batch.payload
        profile = batch.profile
        expected = {row["target"] for row in planned if row["target"] is not None}
        # Match manual edit/publication order: existing offer, then organization/profile.
        list(
            _offers(profile, kind)
            .filter(pk__in=expected)
            .order_by("pk")
            .select_for_update(no_key=True)
        )
        profile = _lock_access(user, kind, profile)
        if batch.expires_at <= timezone.now():
            return batch, False
        keys = {str(row["values"][KEY_FIELDS[kind]]) for row in planned}
        current = _matching_offers(profile, kind, keys)
        inputs = [_as_input(row) for row in planned]
        parts = {
            part.pk: part
            for part in published_parts()
            .filter(pk__in=_part_ids(inputs))
            .order_by("pk")
            .select_for_update(no_key=True)
        }
        errors: list[Diagnostic] = []
        latest = _plan(inputs, kind, profile, current, parts, errors)
        if not errors and latest == planned:
            try:
                with transaction.atomic():
                    _apply(user, profile, kind, planned, current)
            except ValidationError:
                # Known validation/uniqueness races; the inner savepoint rolls back every offer.
                pass
            else:
                batch.status = ImportBatch.Status.APPLIED
                batch.applied_at = timezone.now()
                batch.payload = []
                batch.save(update_fields=("status", "applied_at", "payload"))
                return batch, True

        batch.status = ImportBatch.Status.STALE
        batch.error_count = 1
        batch.payload = []
        batch.save(update_fields=("status", "error_count", "payload"))
        _write_diagnostics(
            batch,
            [
                Diagnostic(
                    0, "", "stale", "Данные изменились после проверки. Загрузите файл заново."
                )
            ],
        )
        return batch, False


def confirm_import(user: Actor, batch_id: UUID, kind: str | None = None) -> ImportBatch:
    if kind is None:
        kind = (
            ImportBatch.objects.filter(pk=batch_id, uploader_id=user.pk)
            .values_list("kind", flat=True)
            .first()
        )
        if kind is None:
            raise Http404
    batch, applied = _confirm(user, batch_id, kind)
    if not applied:
        raise ImportConflict(batch)
    return batch
