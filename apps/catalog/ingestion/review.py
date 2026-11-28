from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import (
    Category,
    IngestedPart,
    IngestionSource,
    Manufacturer,
    Part,
    PartAlias,
)
from apps.catalog.normalization import normalize_article, normalize_name

CREATE_DRAFT = "CREATE_DRAFT"
LINK_EXISTING = "LINK_EXISTING"
REJECT = "REJECT"
State = IngestedPart.State


def can_review(user: User, *, apply: bool = False, link: bool = False) -> bool:
    required = ["catalog.view_ingestedpart", "catalog.review_ingestedpart"]
    if apply or link:
        required.append("catalog.add_part")
    if link:
        required.append("catalog.view_part")
    return user.is_active and user.is_staff and user.has_perms(required)


def _decision_note(note: str) -> str:
    note = note.strip()
    if not note or len(note) > 500 or "\x00" in note:
        raise ValidationError("Укажите обоснование решения (от 1 до 500 символов).")
    return note


def _lock_candidate(candidate_id: int) -> tuple[IngestionSource, IngestedPart]:
    source_id = (
        IngestedPart.objects.filter(pk=candidate_id).values_list("source_id", flat=True).first()
    )
    if source_id is None:
        raise Http404("Кандидат не найден.")
    source = IngestionSource.objects.select_for_update().get(pk=source_id)
    candidate = IngestedPart.objects.select_for_update().get(pk=candidate_id, source=source)
    return source, candidate


@dataclass(frozen=True)
class ApplyResult:
    outcome: str
    part: Part | None = None


@transaction.atomic
def apply_candidate(
    candidate_id: int,
    actor: User,
    *,
    decision: str,
    manufacturer_id: int,
    category_id: int,
    note: str,
    existing_part_id: UUID | None = None,
) -> ApplyResult:
    if not can_review(actor, apply=True, link=decision == LINK_EXISTING):
        raise PermissionDenied
    if decision not in (CREATE_DRAFT, LINK_EXISTING) or (
        (decision == LINK_EXISTING) != (existing_part_id is not None)
    ):
        raise ValidationError("Выберите создание черновика или укажите деталь для привязки.")

    source, candidate = _lock_candidate(candidate_id)
    if candidate.state == State.APPLIED:
        return ApplyResult("already_applied", candidate.part)
    note = _decision_note(note)
    if candidate.state not in (State.PENDING, State.CONFLICT):
        raise ValidationError("Кандидат уже отклонён.")
    if (
        not source.enabled
        or not source.metadata_allowed
        or not (source.approved_at and source.approved_by_id and source.rights_reference.strip())
    ):
        raise ValidationError("У источника нет действующего разрешения на сбор.")
    if IngestedPart.objects.filter(
        source=source,
        external_key=candidate.external_key,
        pk__gt=candidate.pk,
    ).exists():
        raise ValidationError("Найдена более новая редакция. Проверьте её вместо этой.")
    normalized = normalize_article(candidate.part_no)
    if not normalized or normalized != candidate.normalized_no:
        raise ValidationError("Исходный артикул не соответствует сохранённым данным.")

    manufacturer = Manufacturer.objects.select_for_update().filter(pk=manufacturer_id).first()
    category = Category.objects.filter(pk=category_id).first()
    if manufacturer is None or category is None:
        raise ValidationError("Выберите существующего производителя и категорию.")
    if manufacturer.normalized_name != normalize_name(candidate.manufacturer_text):
        raise ValidationError("Производитель не совпадает с заявленным в источнике.")

    aliases = PartAlias.objects.filter(
        kind=PartAlias.Kind.ARTICLE,
        normalized_value=normalized,
        part__manufacturer=manufacturer,
    ).values("part_id")
    related_parts = list(
        Part.objects.filter(manufacturer=manufacturer)
        .filter(Q(normalized_no=normalized) | Q(pk__in=aliases))
        .order_by("pk")
        .select_for_update(no_key=True)
    )

    if decision == LINK_EXISTING:
        part = next((item for item in related_parts if item.pk == existing_part_id), None)
        if (
            part is None
            or part.normalized_no != normalized
            or part.category_id != category.pk
            or (part.publication_state == Part.PublicationState.ARCHIVED)
        ):
            raise ValidationError(
                "Нужна неархивная деталь с тем же основным артикулом, производителем и категорией."
            )
    else:
        previously_applied = IngestedPart.objects.filter(
            state=State.APPLIED,
            mapped_manufacturer=manufacturer,
            normalized_no=normalized,
        )
        if related_parts or previously_applied.exists():
            candidate.state = State.CONFLICT
            candidate.save(update_fields=["state", "updated_at"])
            return ApplyResult("conflict")
        part = Part(
            manufacturer=manufacturer,
            category=category,
            part_no=candidate.part_no,
            normalized_no=normalized,
            name=candidate.name,
            source=f"Ingestion source {source.slug}; candidate {candidate.pk}",
            identity_confirmed=False,
            risk_level=Part.RiskLevel.UNKNOWN,
            publication_state=Part.PublicationState.DRAFT,
        )
        part.full_clean()
        # The manufacturer lock serializes ingestion creates across all sources.
        if (
            Part.objects.filter(manufacturer=manufacturer)
            .filter(Q(normalized_no=normalized) | Q(pk__in=aliases))
            .exists()
        ):
            candidate.state = State.CONFLICT
            candidate.save(update_fields=["state", "updated_at"])
            return ApplyResult("conflict")
        part.save(force_insert=True)

    candidate.state = State.APPLIED
    candidate.part = part
    candidate.mapped_manufacturer = manufacturer
    candidate.mapped_category = category
    candidate.reviewed_by = actor
    candidate.reviewed_at = timezone.now()
    candidate.review_note = note
    candidate.full_clean(validate_unique=False, validate_constraints=False)
    candidate.save(
        update_fields=[
            "state",
            "part",
            "mapped_manufacturer",
            "mapped_category",
            "reviewed_by",
            "reviewed_at",
            "review_note",
            "updated_at",
        ]
    )
    return ApplyResult("created" if decision == CREATE_DRAFT else "linked", part)


@transaction.atomic
def reject_candidate(candidate_id: int, actor: User, *, note: str) -> None:
    if not can_review(actor):
        raise PermissionDenied
    note = _decision_note(note)
    _, candidate = _lock_candidate(candidate_id)
    if candidate.state not in (State.PENDING, State.CONFLICT):
        raise ValidationError("Решение по кандидату уже принято.")
    candidate.state = State.REJECTED
    candidate.reviewed_by = actor
    candidate.reviewed_at = timezone.now()
    candidate.review_note = note
    candidate.full_clean(validate_unique=False, validate_constraints=False)
    candidate.save(
        update_fields=["state", "reviewed_by", "reviewed_at", "review_note", "updated_at"]
    )
