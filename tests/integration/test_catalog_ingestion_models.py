import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.catalog.models import CatalogSource, IngestionSource


@pytest.fixture
def ingestion_source(db):
    catalog_source = CatalogSource.objects.create(title="Offline test", reference="Test harness")
    return IngestionSource.objects.create(
        slug="test",
        catalog_source=catalog_source,
        adapter=IngestionSource.Adapter.PART_LINKS,
        seed_url="https://example.test/parts/",
        allowed_hosts=["example.test"],
        allowed_path_prefixes={"example.test": ["/parts"]},
        adapter_config={
            "container_selector": "main",
            "link_selector": "a",
            "manufacturer_text": "Test brand",
        },
    )


def test_source_disabled_by_default_and_cannot_enable_without_approval(ingestion_source):
    assert not ingestion_source.enabled
    ingestion_source.enabled = True
    with pytest.raises(ValidationError):
        ingestion_source.save()


def test_approval_is_cleared_when_scope_changes(ingestion_source, django_user_model):
    admin = django_user_model.objects.create_superuser(email="admin@example.test", password="test")
    ingestion_source.metadata_allowed = True
    ingestion_source.rights_reference = "Test harness, no live permission"
    ingestion_source.save()
    ingestion_source.save(approve_by=admin)
    assert ingestion_source.enabled
    assert ingestion_source.approved_at <= timezone.now()

    ingestion_source.seed_url = "https://example.test/parts/section"
    ingestion_source.save(approve_by=admin)
    ingestion_source.refresh_from_db()
    assert not ingestion_source.enabled
    assert ingestion_source.approved_by is None
    assert ingestion_source.approved_at is None


@pytest.fixture
def operator(db, django_user_model):
    return django_user_model.objects.create_superuser(
        email="operator@example.test", password="test"
    )


@pytest.fixture
def approved_source(ingestion_source, operator):
    ingestion_source.metadata_allowed = True
    ingestion_source.rights_reference = "Offline test harness"
    ingestion_source.save()
    ingestion_source.save(approve_by=operator)
    return ingestion_source
