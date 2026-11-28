from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Barrier, Event

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connections
from django.urls import reverse
from django.utils import timezone
from test_catalog_ingestion_models import approved_source as approved_source
from test_catalog_ingestion_models import ingestion_source as ingestion_source
from test_catalog_ingestion_models import operator as operator

from apps.catalog.ingestion.http import IngestionError
from apps.catalog.ingestion.review import (
    CREATE_DRAFT,
    LINK_EXISTING,
    apply_candidate,
    reject_candidate,
)
from apps.catalog.ingestion.services import fail_stale_run, run_ingestion
from apps.catalog.models import (
    Category,
    Compatibility,
    IngestedDrawing,
    IngestedPart,
    IngestionRun,
    IngestionSource,
    Manufacturer,
    Part,
    PartAlias,
)

PAGE = "https://example.test/parts/"


class OfflineFetcher:
    def __init__(self, pages, assets=None):
        self.pages = pages
        self.assets = assets or {}
        self.total_bytes = 0
        self.requests: list[str] = []

    def __call__(self, policy, interval, *, guard, **limits):
        self.guard = guard
        self.policy = policy
        return self

    def check_deadline(self):
        pass

    def fetch_html(self, url):
        self.guard()
        self.requests.append(self.policy.validate(url))
        body = self.pages[url]
        if callable(body):
            body = body()
        self.total_bytes += len(body)
        return url, body

    def fetch_asset(self, url):
        self.guard()
        self.requests.append(self.policy.validate(url))
        data, mime = self.assets[url]
        self.total_bytes += len(data)
        return url, data, mime


def links(*rows):
    return "<main>" + "".join(f'<a href="/parts/link/">{row}</a>' for row in rows) + "</main>"


def stage(source, *rows):
    report = run_ingestion(
        source.slug, apply=True, fetcher_factory=OfflineFetcher({PAGE: links(*rows)})
    )
    assert report.status == IngestionRun.Status.SUCCEEDED, report
    return IngestedPart.objects.get(last_seen_run_id=report.run_id)


@pytest.fixture
def taxonomy(db):
    return (
        Manufacturer.objects.create(name="Test brand"),
        Category.objects.create(name="Parts", slug="parts"),
    )


def test_dry_run_and_repeat_stage_125_rows(approved_source, settings, tmp_path):
    root = tmp_path / "not-created"
    settings.CATALOG_INGESTION_PRIVATE_ROOT = root
    fetcher = OfflineFetcher({PAGE: links(*(f"Row (ID-{i:03})" for i in range(125)))})
    dry = run_ingestion(approved_source.slug, fetcher_factory=fetcher)
    assert dry.status == "SUCCEEDED"
    assert dry.stats["candidates_valid"] == 125
    assert not root.exists()
    assert IngestionRun.objects.count() == 0
    assert IngestedPart.objects.count() == 0

    first = run_ingestion(approved_source.slug, apply=True, fetcher_factory=fetcher)
    second = run_ingestion(approved_source.slug, apply=True, fetcher_factory=fetcher)
    assert first.status == second.status == "SUCCEEDED"
    assert first.stats["candidates_new"] == second.stats["candidates_repeated"] == 125
    assert second.stats["candidates_new"] == 0
    assert (
        IngestedPart.objects.filter(
            first_seen_run_id=first.run_id, last_seen_run_id=second.run_id
        ).count()
        == 125
    )
    assert not Part.objects.exists()
    assert not root.exists()


def test_no_fetch_before_approval_and_cli_flags(ingestion_source, monkeypatch):
    def not_called(*args, **kwargs):
        pytest.fail("Source contacted before permission")

    monkeypatch.setattr(
        "apps.catalog.management.commands.ingest_catalog.run_ingestion", run_ingestion
    )
    report = run_ingestion(ingestion_source.slug, apply=True, fetcher_factory=not_called)
    assert report.diagnostics[0]["code"] == "source_not_approved"
    assert not IngestionRun.objects.exists()
    output = StringIO()
    with pytest.raises(CommandError):
        call_command(
            "ingest_catalog",
            "--source",
            ingestion_source.slug,
            "--download-drawings",
            stdout=output,
        )
    assert "download_requires_apply" in output.getvalue()


def test_partial_conflicts_and_failed_empty_input(approved_source):
    fetcher = OfflineFetcher({PAGE: links("One (0001)", "Different (0001)", "Valid (0002)", "Bad")})
    report = run_ingestion(approved_source.slug, apply=True, fetcher_factory=fetcher)
    assert report.status == "PARTIAL"
    assert report.stats["candidates_conflicted"] == 1
    assert report.stats["candidates_rejected"] == 1
    assert set(IngestedPart.objects.values_list("part_no", flat=True)) == {"0002"}

    empty = run_ingestion(
        approved_source.slug,
        apply=True,
        fetcher_factory=OfflineFetcher({PAGE: "<main></main>"}),
    )
    assert empty.status == "FAILED"
    assert empty.diagnostics


def test_pagination_loop_is_partial(approved_source, operator):
    approved_source.adapter_config["next_selector"] = "nav a"
    approved_source.save()
    approved_source.save(approve_by=operator)
    second = PAGE + "second/"
    fetcher = OfflineFetcher(
        {
            PAGE: links("One (0001)") + f'<nav><a href="{second}">next</a></nav>',
            second: links("Two (0002)") + f'<nav><a href="{PAGE}">next</a></nav>',
        }
    )
    report = run_ingestion(approved_source.slug, apply=True, fetcher_factory=fetcher)
    assert report.status == "PARTIAL"
    assert report.stats["pages"] == 2
    assert report.stats["candidates_new"] == 2
    assert report.diagnostics[0]["code"] == "page_loop"


def test_revocation_and_staging_rollback(approved_source, operator, monkeypatch):
    def revoke():
        IngestionSource.objects.filter(pk=approved_source.pk).update(enabled=False)
        return links("One (0001)")

    revoked = run_ingestion(
        approved_source.slug, apply=True, fetcher_factory=OfflineFetcher({PAGE: revoke})
    )
    assert revoked.status == "FAILED"
    assert revoked.diagnostics[-1]["code"] == "source_changed"
    assert not IngestedPart.objects.exists()
    approved_source.refresh_from_db()
    approved_source.save(approve_by=operator)

    save = IngestedPart.save

    def fail_second(candidate, *args, **kwargs):
        if candidate.part_no == "0002":
            raise IntegrityError("test")
        save(candidate, *args, **kwargs)

    monkeypatch.setattr(IngestedPart, "save", fail_second)
    rolled_back = run_ingestion(
        approved_source.slug,
        apply=True,
        fetcher_factory=OfflineFetcher({PAGE: links("One (0001)", "Two (0002)")}),
    )
    assert rolled_back.status == "FAILED"
    assert rolled_back.stats["candidates_new"] == 0
    assert rolled_back.run_id is not None
    assert IngestionRun.objects.get(pk=rolled_back.run_id).status == "FAILED"
    assert not IngestedPart.objects.exists()


def test_pdf_index_without_parts_and_versioned_quarantine(
    approved_source, operator, settings, tmp_path
):
    root = tmp_path / "private"
    settings.CATALOG_INGESTION_PRIVATE_ROOT = root
    approved_source.adapter = "PDF_INDEX"
    approved_source.adapter_config = {"container_selector": "main", "link_selector": "a"}
    approved_source.save()
    approved_source.save(approve_by=operator)
    catalog_a = PAGE + "one.pdf"
    catalog_b = PAGE + "copy.pdf"
    page = f'<main><a href="{catalog_a}">PDF</a><a href="{catalog_b}">PDF copy</a></main>'
    pdf = b"%PDF-1.7\ntransport test only"
    fetcher = OfflineFetcher(
        {
            PAGE: page,
        },
        {catalog_a: (pdf, "application/pdf"), catalog_b: (pdf, "application/pdf")},
    )
    blocked = run_ingestion(
        approved_source.slug, apply=True, download=True, fetcher_factory=fetcher
    )
    assert blocked.diagnostics[0]["code"] == "download_not_approved"
    assert not fetcher.requests
    linked = run_ingestion(approved_source.slug, apply=True, fetcher_factory=fetcher)
    assert linked.status == "SUCCEEDED"
    assert IngestedDrawing.objects.filter(status="LINK_ONLY").count() == 2
    assert not root.exists()

    approved_source.download_allowed = True
    approved_source.save()
    approved_source.save(approve_by=operator)
    for expected in (1, 0):
        downloaded = run_ingestion(
            approved_source.slug, apply=True, download=True, fetcher_factory=fetcher
        )
        assert downloaded.status == "SUCCEEDED", downloaded
        assert downloaded.stats["drawings_downloaded"] == expected
    revisions = IngestedDrawing.objects.filter(status="QUARANTINED")
    assert revisions.count() == 2
    assert len(set(revisions.values_list("storage_key", flat=True))) == 1
    assert next(root.glob("sha256/*/*")).read_bytes() == pdf

    fetcher.assets[catalog_a] = (pdf + b"\nnew content", "application/pdf")
    changed = run_ingestion(
        approved_source.slug, apply=True, download=True, fetcher_factory=fetcher
    )
    assert changed.status == "SUCCEEDED"
    assert revisions.count() == 3
    assert not IngestedPart.objects.exists()
    assert not Part.objects.exists()


def test_stale_run_explicit_recovery(approved_source):
    run = IngestionRun.objects.create(
        source=approved_source,
        status="RUNNING",
        started_at=timezone.now(),
        source_snapshot={},
    )
    with pytest.raises(IngestionError, match="10 минут"):
        fail_stale_run(run.pk)
    run.started_at -= timedelta(minutes=11)
    run.save(update_fields=["started_at"])
    report = fail_stale_run(run.pk)
    assert report.status == "FAILED"
    assert IngestionRun.objects.get(pk=run.pk).finished_at is not None
    with pytest.raises(IngestionError):
        fail_stale_run(run.pk)


def test_review_revision_conflict_and_explicit_link(approved_source, operator, taxonomy):
    brand, cat = taxonomy
    first = stage(approved_source, "One (0001)")
    reject_candidate(first.pk, operator, note="Older evidence")
    repeated = stage(approved_source, "One (0001)")
    assert repeated.pk == first.pk
    assert repeated.review_note == "Older evidence"
    older_pending = stage(approved_source, "New name (0001)")
    new = stage(approved_source, "Most recent (0001)")
    fields = {"manufacturer_id": brand.pk, "category_id": cat.pk, "note": "Reviewed evidence"}
    with pytest.raises(ValidationError, match="новая редакция"):
        apply_candidate(older_pending.pk, operator, decision=CREATE_DRAFT, **fields)

    existing = Part.objects.create(
        manufacturer=brand,
        category=cat,
        part_no="0001",
        name="Published",
        publication_state="PUBLISHED",
        source="Existing source",
    )
    before = Part.objects.values().get(pk=existing.pk)
    conflict = apply_candidate(new.pk, operator, decision=CREATE_DRAFT, **fields)
    assert conflict.outcome == "conflict"
    assert IngestedPart.objects.get(pk=new.pk).state == "CONFLICT"
    linked = apply_candidate(
        new.pk,
        operator,
        decision=LINK_EXISTING,
        existing_part_id=existing.pk,
        **fields,
    )
    assert linked.outcome == "linked"
    assert Part.objects.values().get(pk=existing.pk) == before
    assert (
        apply_candidate(new.pk, operator, decision=CREATE_DRAFT, **fields).outcome
        == "already_applied"
    )


def test_archived_and_alias_conflict_and_wrong_mapping(approved_source, operator, taxonomy):
    brand, cat = taxonomy
    archived = Part.objects.create(
        manufacturer=brand,
        category=cat,
        part_no="A",
        name="Archived",
        publication_state="ARCHIVED",
        source="Existing",
    )
    PartAlias.objects.create(
        part=archived, kind="ARTICLE", value="B", source=approved_source.catalog_source
    )
    candidate = stage(approved_source, "New (B)")
    fields = {"manufacturer_id": brand.pk, "category_id": cat.pk, "note": "Reviewed"}
    wrong = Manufacturer.objects.create(name="Another brand")
    with pytest.raises(ValidationError, match="Производитель"):
        apply_candidate(
            candidate.pk, operator, decision=CREATE_DRAFT, **{**fields, "manufacturer_id": wrong.pk}
        )
    assert (
        apply_candidate(candidate.pk, operator, decision=CREATE_DRAFT, **fields).outcome
        == "conflict"
    )
    with pytest.raises(ValidationError, match="неархивная"):
        apply_candidate(
            candidate.pk,
            operator,
            decision=LINK_EXISTING,
            existing_part_id=archived.pk,
            **fields,
        )


def test_draft_stays_private(approved_source, operator, taxonomy, client, django_user_model):
    brand, cat = taxonomy
    candidate = stage(approved_source, "One (0001)")
    fields = {"manufacturer_id": brand.pk, "category_id": cat.pk, "note": "Reviewed"}
    ordinary = django_user_model.objects.create_user(email="ordinary@example.test", password="test")
    with pytest.raises(PermissionDenied):
        apply_candidate(candidate.pk, ordinary, decision=CREATE_DRAFT, **fields)
    result = apply_candidate(candidate.pk, operator, decision=CREATE_DRAFT, **fields)
    assert result.part is not None
    assert result.part.publication_state == "DRAFT"
    assert not result.part.identity_confirmed
    assert result.part.risk_level == "UNKNOWN"
    assert not Compatibility.objects.exists()
    assert client.get(reverse("catalog:detail", args=[result.part.pk])).status_code == 404
    listing = client.get(reverse("catalog:list"), {"q": "0001"})
    assert not listing.context["page_obj"].object_list


@pytest.mark.django_db(transaction=True)
def test_concurrent_staging_and_promotion(approved_source, operator, taxonomy):
    brand, cat = taxonomy
    second_source = IngestionSource(
        **{key: value for key, value in approved_source.scope().items() if key != "slug"},
        slug="second",
    )
    second_source.save()
    second_source.save(approve_by=operator)
    entered = Event()
    release = Event()

    def held_page():
        entered.set()
        assert release.wait(5)
        return links("One (0001)")

    def first_run():
        try:
            return run_ingestion(
                approved_source.slug,
                apply=True,
                fetcher_factory=OfflineFetcher({PAGE: held_page}),
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(first_run)
        try:
            assert entered.wait(5)
            competing = run_ingestion(
                approved_source.slug,
                apply=True,
                fetcher_factory=OfflineFetcher({PAGE: links("One (0001)")}),
            )
            assert competing.diagnostics[0]["code"] == "run_in_progress"
        finally:
            release.set()
        first = future.result(timeout=10)
    assert first.status == "SUCCEEDED"
    candidate_a = IngestedPart.objects.get(last_seen_run_id=first.run_id)
    candidate_b = stage(second_source, "One (0001)")

    barrier = Barrier(2)

    def promote(pk):
        try:
            barrier.wait(timeout=5)
            return apply_candidate(
                pk,
                operator,
                decision=CREATE_DRAFT,
                manufacturer_id=brand.pk,
                category_id=cat.pk,
                note="Reviewed",
            ).outcome
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(promote, (candidate_a.pk, candidate_b.pk))) == [
            "conflict",
            "created",
        ]
    assert Part.objects.count() == 1
