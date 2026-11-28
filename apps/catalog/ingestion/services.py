from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.utils import timezone

from apps.catalog.models import IngestedDrawing, IngestedPart, IngestionRun, IngestionSource
from apps.catalog.normalization import normalize_name

from .adapters import ParsedDrawing, ParsedPart, parse_page
from .http import IngestionError, SafeFetcher, SourcePolicy
from .storage import QuarantineStorage

MAX_PAGES = 20
MAX_ROWS = 1000
MAX_ASSETS = 50
Status = IngestionRun.Status


@dataclass
class RunReport:
    status: str = Status.FAILED
    run_id: UUID | None = None
    dry_run: bool = True
    stats: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(
            (
                "pages",
                "candidates_discovered",
                "candidates_valid",
                "candidates_new",
                "candidates_repeated",
                "candidates_conflicted",
                "candidates_rejected",
                "drawings_linked",
                "drawings_downloaded",
                "drawings_reused",
                "errors",
                "bytes",
            ),
            0,
        )
    )
    diagnostics: list[dict[str, str]] = field(default_factory=list)
    examples: list[dict[str, str]] = field(default_factory=list)

    def error(self, code: str, message: str, url: str = "", locator: str = "") -> None:
        self.stats["errors"] += 1
        if len(self.diagnostics) < 200:
            parsed = urlsplit(url)
            self.diagnostics.append(
                {
                    "code": code,
                    "message": message,
                    "url": urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")),
                    "locator": locator,
                }
            )

    def record_failure(self, exc: IngestionError, url: str = "") -> None:
        self.error(exc.code, exc.message, url)


@dataclass(frozen=True)
class DrawingEvidence:
    ref: ParsedDrawing
    digest: str = ""
    key: str = ""
    mime_type: str = ""
    size: int | None = None


def _hash(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256(data.encode()).hexdigest()


def _part_evidence(part: ParsedPart) -> dict[str, Any]:
    fields = asdict(part)
    del fields["drawings"]
    return fields


def _source_payload(part: ParsedPart) -> dict[str, Any]:
    fields = _part_evidence(part)
    # Generated row ordinals can change without any change to the source record.
    _, _, anchor_url = fields.pop("evidence_locator").partition(" ")
    return {**fields, "anchor_url": anchor_url}


def _occurrence(part: ParsedPart) -> str:
    return _hash(
        {
            "page": part.page_url,
            "brand": normalize_name(part.manufacturer_text),
            "article": part.normalized_no,
            "machine": part.machine_text,
            "assembly": part.assembly_text,
            "position": part.position_text,
        }
    )


def _snapshot(source: IngestionSource) -> dict[str, Any]:
    return {
        **source.scope(),
        "enabled": source.enabled,
        "approved_by": source.approved_by_id,
        "approved_at": source.approved_at.isoformat() if source.approved_at else None,
    }


def _permission(source: IngestionSource | None, downloading: bool = False) -> SourcePolicy:
    if (
        source is None
        or not source.enabled
        or not source.metadata_allowed
        or (
            not source.rights_reference.strip()
            or not source.approved_by_id
            or not source.approved_at
        )
    ):
        raise IngestionError("source_not_approved", "Источник не найден или не одобрен для сбора.")
    if downloading and not source.download_allowed:
        raise IngestionError("download_not_approved", "Хранение файлов для источника не разрешено.")
    if not 2 <= source.min_interval_seconds <= 60:
        raise IngestionError("invalid_interval", "Некорректный интервал запросов к источнику.")
    try:
        source.full_clean(validate_unique=False, validate_constraints=False)
    except ValidationError as exc:
        raise IngestionError("invalid_source", "Некорректные настройки источника.") from exc
    return SourcePolicy(source.allowed_hosts, source.allowed_path_prefixes)


def _ensure_current(source: IngestionSource | None, snapshot: dict[str, Any]) -> None:
    if source is None or not source.enabled or _snapshot(source) != snapshot:
        raise IngestionError(
            "source_changed", "Одобрение отозвано или настройки источника изменились."
        )


@transaction.atomic
def _begin_apply(source_id: int, snapshot: dict[str, Any]) -> IngestionRun:
    source = IngestionSource.objects.select_for_update().get(pk=source_id)
    _ensure_current(source, snapshot)
    if IngestionRun.objects.filter(source_id=source_id, status=Status.RUNNING).exists():
        raise IngestionError("run_in_progress", "Для источника уже выполняется импорт.")
    run = IngestionRun(
        source=source,
        status=Status.RUNNING,
        started_at=timezone.now(),
        source_snapshot=snapshot,
    )
    run.full_clean()
    run.save(force_insert=True)
    return run


def _finish(run: IngestionRun, report: RunReport) -> None:
    run.status = report.status
    run.finished_at = timezone.now()
    run.stats = report.stats
    run.diagnostics = report.diagnostics
    run.full_clean(exclude=["source_snapshot"], validate_unique=False, validate_constraints=False)
    run.save(update_fields=["status", "finished_at", "stats", "diagnostics", "updated_at"])


@transaction.atomic
def _fail(run: IngestionRun, report: RunReport) -> None:
    IngestionSource.objects.select_for_update().get(pk=run.source_id)
    current = IngestionRun.objects.select_for_update().get(pk=run.pk)
    if current.status == Status.RUNNING:
        _finish(current, report)


@transaction.atomic
def fail_stale_run(run_id: UUID) -> RunReport:
    run = IngestionRun.objects.filter(pk=run_id).first()
    if run is None:
        raise IngestionError("run_missing", "Запуск не найден.")
    IngestionSource.objects.select_for_update().get(pk=run.source_id)
    run = IngestionRun.objects.select_for_update().get(pk=run_id)
    if run.status != Status.RUNNING or timezone.now() - run.started_at <= timedelta(minutes=10):
        raise IngestionError(
            "run_not_stale", "Запуск завершён или с момента запуска прошло не более 10 минут."
        )
    report = RunReport(run_id=run_id, dry_run=False)
    report.error("stale_run", "Незавершённый запуск закрыт оператором после истечения лимита.")
    _finish(run, report)
    return report


def _collect_pages(
    source: IngestionSource,
    fetcher: SafeFetcher,
    policy: SourcePolicy,
    report: RunReport,
    max_pages: int,
    max_rows: int,
) -> tuple[dict[str, ParsedPart], set[ParsedDrawing]]:
    candidates: dict[str, ParsedPart] = {}
    standalone: set[ParsedDrawing] = set()
    conflicts: set[str] = set()
    visited: set[str] = set()
    url: str | None = policy.validate(source.seed_url)
    while url:
        if report.stats["pages"] >= max_pages or report.stats["candidates_discovered"] >= max_rows:
            report.error("page_or_row_cap", "Достигнут лимит страниц или строк.", url)
            break
        if url in visited:
            report.error("page_loop", "Ссылка ведёт на уже обработанную страницу.", url)
            break
        visited.add(url)
        try:
            final_url, document = fetcher.fetch_html(url)
            if final_url != url and final_url in visited:
                report.error(
                    "page_loop", "Перенаправление на уже обработанную страницу.", final_url
                )
                break
            visited.add(final_url)
            report.stats["pages"] += 1
            result = parse_page(
                source.adapter,
                source.adapter_config,
                document,
                final_url,
                policy,
                max_rows=max_rows - report.stats["candidates_discovered"],
                check_deadline=fetcher.check_deadline,
            )
        except IngestionError as exc:
            if exc.code == "source_changed":
                raise
            report.record_failure(exc, url)
            break
        report.stats["candidates_discovered"] += result.inspected_rows
        report.stats["candidates_rejected"] += result.rejected_rows
        for error in result.diagnostics:
            report.error(error.code, error.message, final_url, error.locator)
        standalone.update(result.drawings)
        for part in result.parts:
            key = _occurrence(part)
            if key in conflicts:
                continue
            previous = candidates.get(key)
            if previous:
                if _source_payload(previous) != _source_payload(part) or (
                    previous.drawings != part.drawings
                ):
                    conflicts.add(key)
                    del candidates[key]
                    report.error(
                        "occurrence_conflict",
                        "Для одной позиции получены разные данные.",
                        part.page_url,
                        part.evidence_locator,
                    )
            else:
                candidates[key] = part
        url = result.next_url
    report.stats["candidates_conflicted"] = len(conflicts)
    report.stats["candidates_valid"] = len(candidates)
    return candidates, standalone


def _drawing_evidence(
    references: set[ParsedDrawing],
    fetcher: SafeFetcher,
    report: RunReport,
    download: bool,
    guard: Callable[[], None],
) -> dict[ParsedDrawing, DrawingEvidence]:
    public_roots = [Path(settings.STATIC_ROOT), *settings.STATICFILES_DIRS]
    if getattr(settings, "MEDIA_ROOT", ""):
        public_roots.append(Path(settings.MEDIA_ROOT))
    storage = QuarantineStorage(settings.CATALOG_INGESTION_PRIVATE_ROOT, public_roots=public_roots)
    drawings: dict[ParsedDrawing, DrawingEvidence] = {}
    sorted_refs = sorted(references, key=lambda ref: (ref.url, ref.kind))
    if len(sorted_refs) > MAX_ASSETS:
        report.error("drawing_cap", "Число ссылок на материалы превысило допустимый предел.")
    conflicts = {
        item.url
        for item, next_item in zip(sorted_refs, sorted_refs[1:], strict=False)
        if item.url == next_item.url
    }
    for ref in sorted_refs[:MAX_ASSETS]:
        if ref.url in conflicts:
            report.error(
                "drawing_kind_conflict", "Для одного URL указаны разные типы материала.", ref.url
            )
            continue
        evidence = DrawingEvidence(ref)
        if download:
            try:
                _, data, mime = fetcher.fetch_asset(ref.url)
                if ref.kind == IngestedDrawing.Kind.CATALOG_PDF and mime != "application/pdf":
                    raise IngestionError("expected_pdf", "Ссылка на каталог не вернула PDF.")
                guard()
                fetcher.check_deadline()
                digest, key, reused = storage.store(data, mime)
                evidence = DrawingEvidence(ref, digest, key, mime, len(data))
                report.stats["drawings_reused" if reused else "drawings_downloaded"] += 1
            except IngestionError as exc:
                if exc.code in {"source_changed", "run_closed"}:
                    raise
                report.record_failure(exc, ref.url)
        drawings[ref] = evidence
    return drawings


def _stage_drawing(run: IngestionRun, evidence: DrawingEvidence) -> IngestedDrawing:
    key = sha256(evidence.ref.url.encode()).hexdigest()
    existing = IngestedDrawing.objects.filter(
        source_id=run.source_id,
        url_key=key,
        content_sha256=evidence.digest,
    ).first()
    if existing:
        return existing
    drawing = IngestedDrawing(
        source=run.source,
        url=evidence.ref.url,
        url_key=key,
        kind=evidence.ref.kind,
        content_sha256=evidence.digest,
        storage_key=evidence.key,
        mime_type=evidence.mime_type,
        size_bytes=evidence.size,
        last_seen_run=run,
        status=IngestedDrawing.Status.QUARANTINED
        if evidence.digest
        else IngestedDrawing.Status.LINK_ONLY,
        retrieved_at=timezone.now() if evidence.digest else None,
    )
    drawing.full_clean(validate_unique=False, validate_constraints=False)
    drawing.save(force_insert=True)
    return drawing


@transaction.atomic
def stage_results(
    run: IngestionRun,
    candidates: dict[str, ParsedPart],
    evidence: dict[ParsedDrawing, DrawingEvidence],
    report: RunReport,
) -> None:
    source = IngestionSource.objects.select_for_update().get(pk=run.source_id)
    _ensure_current(source, run.source_snapshot)
    run = IngestionRun.objects.select_for_update().get(pk=run.pk)
    if run.status != Status.RUNNING:
        raise IngestionError("run_closed", "Запуск уже закрыт; записи не сохранены.")

    staged_drawings = {}
    for ref, entry in evidence.items():
        drawing = _stage_drawing(run, entry)
        if drawing.kind != ref.kind:
            report.error(
                "drawing_kind_changed", "Тип материала отличается от сохранённого.", ref.url
            )
            continue
        if drawing.last_seen_run_id != run.pk:
            IngestedDrawing.objects.filter(pk=drawing.pk).update(last_seen_run=run)
        staged_drawings[ref] = drawing

    for key, part in candidates.items():
        if not all(ref in staged_drawings for ref in part.drawings):
            report.error(
                "drawing_evidence_missing",
                "Не удалось сохранить связанные материалы кандидата.",
                part.page_url,
                part.evidence_locator,
            )
            report.stats["candidates_rejected"] += 1
            report.stats["candidates_valid"] -= 1
            continue
        fields = _part_evidence(part)
        payload = _hash(
            {
                **_source_payload(part),
                "drawings": [(ref.url, ref.kind, evidence[ref].digest) for ref in part.drawings],
            }
        )
        existing = IngestedPart.objects.filter(
            source=source,
            external_key=key,
            payload_sha256=payload,
        ).first()
        if existing:
            IngestedPart.objects.filter(pk=existing.pk).update(last_seen_run=run)
            report.stats["candidates_repeated"] += 1
            continue
        candidate = IngestedPart(
            source=source,
            external_key=key,
            payload_sha256=payload,
            first_seen_run=run,
            last_seen_run=run,
            **fields,
        )
        candidate.full_clean(validate_unique=False, validate_constraints=False)
        candidate.save(force_insert=True)
        candidate.drawings.set(staged_drawings[ref] for ref in part.drawings)
        report.stats["candidates_new"] += 1

    report.stats["drawings_linked"] = len(staged_drawings)
    _set_verdict(report)
    _finish(run, report)


def _set_verdict(report: RunReport) -> None:
    counts = report.stats
    if not counts["candidates_valid"] and not counts["drawings_linked"]:
        report.error("empty_run", "Не получено ни одной пригодной детали или ссылки на материал.")
    elif counts["errors"]:
        report.status = Status.PARTIAL
    else:
        report.status = Status.SUCCEEDED


def run_ingestion(
    slug: str,
    *,
    apply: bool = False,
    download: bool = False,
    max_pages: int = MAX_PAGES,
    max_rows: int = MAX_ROWS,
    fetcher_factory: Callable[..., SafeFetcher] = SafeFetcher,
) -> RunReport:
    report = RunReport(dry_run=not apply)
    run = None
    fetcher = None
    try:
        if not 1 <= max_pages <= MAX_PAGES or not 1 <= max_rows <= MAX_ROWS:
            raise IngestionError(
                "invalid_limits", "Лимиты можно только уменьшить, до одного включительно."
            )
        if download and not apply:
            raise IngestionError("download_requires_apply", "Для скачивания требуется --apply.")
        source = IngestionSource.objects.filter(slug=slug).first()
        policy = _permission(source, download)
        assert source is not None
        snapshot = _snapshot(source)

        def guard() -> None:
            _ensure_current(IngestionSource.objects.filter(pk=source.pk).first(), snapshot)
            if run and not IngestionRun.objects.filter(pk=run.pk, status=Status.RUNNING).exists():
                raise IngestionError("run_closed", "Запуск уже закрыт.")

        if apply:
            run = _begin_apply(source.pk, snapshot)
            report.run_id = run.pk
        fetcher = fetcher_factory(
            policy,
            source.min_interval_seconds,
            guard=guard,
            max_html_pages=max_pages,
            max_assets=MAX_ASSETS,
        )
        candidates, standalone = _collect_pages(
            source, fetcher, policy, report, max_pages, max_rows
        )
        refs = standalone | {ref for part in candidates.values() for ref in part.drawings}
        drawings = _drawing_evidence(refs, fetcher, report, download, guard)
        report.stats["bytes"] = fetcher.total_bytes
        guard()
        if run:
            stage_results(run, candidates, drawings, report)
        else:
            report.stats["drawings_linked"] = len(drawings)
            report.examples = [
                {"part_no": item.part_no, "locator": item.evidence_locator.split(" ")[0]}
                for item in list(candidates.values())[:5]
            ]
            _set_verdict(report)
    except (Exception, KeyboardInterrupt) as exc:
        report.status = Status.FAILED
        if isinstance(exc, IngestionError):
            report.record_failure(exc)
        elif isinstance(exc, KeyboardInterrupt):
            report.error("interrupted", "Импорт прерван оператором.")
        elif isinstance(exc, (DatabaseError, ValidationError, OSError)):
            report.error("run_failed", "Не удалось выполнить или сохранить импорт.")
        else:
            report.error("unexpected_failure", "Импорт остановлен из-за непредвиденной ошибки.")
        if fetcher:
            report.stats["bytes"] = fetcher.total_bytes
        for counter in ("candidates_new", "candidates_repeated", "drawings_linked"):
            report.stats[counter] = 0
        if report.stats["drawings_downloaded"] or report.stats["drawings_reused"]:
            report.error(
                "reconcile_quarantine",
                "Проверьте карантин: сохранённые файлы могут остаться без записи.",
            )
        if run:
            try:
                _fail(run, report)
            except (DatabaseError, ValidationError):
                report.error(
                    "status_write_failed",
                    "Не удалось закрыть запуск в БД; проверьте его состояние.",
                )
    return report
