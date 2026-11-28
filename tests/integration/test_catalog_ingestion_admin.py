from typing import Any

from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from test_catalog_ingestion_models import approved_source as approved_source
from test_catalog_ingestion_models import ingestion_source as ingestion_source
from test_catalog_ingestion_models import operator as operator
from test_catalog_ingestion_workflow import stage
from test_catalog_ingestion_workflow import taxonomy as taxonomy

from apps.catalog.ingestion.review import CREATE_DRAFT, REJECT
from apps.catalog.models import IngestedPart, Part


def test_candidate_view_restrictions_and_forged_post(approved_source, django_user_model, client):
    candidate = stage(approved_source, "&lt;svg onload=alert(1)&gt; (0001)")
    change = reverse("admin:catalog_ingestedpart_change", args=[candidate.pk])
    review = reverse("admin:catalog_ingestedpart_review", args=[candidate.pk])
    assert client.get(change).status_code == 302
    assert client.get(review).status_code == 302
    ordinary = django_user_model.objects.create_user(email="vendor@example.test", password="test")
    client.force_login(ordinary)
    assert client.get(review).status_code == 302
    staff = django_user_model.objects.create_user(
        email="staff@example.test",
        password="test",
        is_staff=True,
    )
    client.force_login(staff)
    assert client.get(change).status_code == 403
    assert client.post(review, {"decision": REJECT, "note": "Forged"}).status_code == 403
    grants = Permission.objects.filter(
        content_type__app_label="catalog",
        codename__in=["view_ingestedpart", "review_ingestedpart"],
    )
    staff.user_permissions.add(*grants)
    client.force_login(staff)
    page = client.get(review)
    assert page.status_code == 200
    assert b"&lt;svg onload=alert(1)&gt;" in page.content
    assert b"<svg onload=alert(1)>" not in page.content
    assert client.get(review, {"decision": REJECT, "note": "GET not a decision"}).status_code == 200
    assert IngestedPart.objects.get(pk=candidate.pk).state == "PENDING"
    assert client.post(change, {"state": "APPLIED"}).status_code == 403
    assert (
        client.get(reverse("admin:catalog_ingestedpart_delete", args=[candidate.pk])).status_code
        == 403
    )
    assert client.post(review, {"decision": CREATE_DRAFT, "note": "Forged"}).status_code == 200
    assert not Part.objects.exists()
    assert client.post(review, {"decision": REJECT, "note": "Reviewed"}).status_code == 302
    assert IngestedPart.objects.get(pk=candidate.pk).state == "REJECTED"


def test_review_csrf_and_superuser_can_create_draft(approved_source, operator, taxonomy):
    candidate = stage(approved_source, "One (0001)")
    brand, cat = taxonomy
    review = reverse("admin:catalog_ingestedpart_review", args=[candidate.pk])
    change = reverse("admin:catalog_ingestedpart_change", args=[candidate.pk])
    client = Client(enforce_csrf_checks=True)
    client.force_login(operator)
    assert review.encode() in client.get(change).content
    data: dict[str, Any] = {
        "decision": CREATE_DRAFT,
        "note": "Recorded evidence",
        "manufacturer": brand.pk,
        "category": cat.pk,
    }
    assert client.post(review, data).status_code == 403
    assert IngestedPart.objects.get(pk=candidate.pk).state == "PENDING"
    assert client.get(review).status_code == 200
    data["csrfmiddlewaretoken"] = client.cookies["csrftoken"].value
    assert client.post(review, data).status_code == 302
    assert Part.objects.get().publication_state == "DRAFT"


def test_source_admin_restricted_and_two_step_approval(
    ingestion_source, operator, django_user_model, client
):
    source = ingestion_source
    path = reverse("admin:catalog_ingestionsource_change", args=[source.pk])
    staff = django_user_model.objects.create_user(
        email="ordinary-staff@example.test",
        password="test",
        is_staff=True,
    )
    staff.user_permissions.add(
        *Permission.objects.filter(
            content_type__model="ingestionsource",
            codename__in=["view_ingestionsource", "change_ingestionsource"],
        )
    )
    client.force_login(staff)
    assert client.get(path).status_code == 403
    assert client.post(path, {"approve_now": "on"}).status_code == 403

    client.force_login(operator)
    data = {
        "slug": source.slug,
        "catalog_source": source.catalog_source_id,
        "adapter": source.adapter,
        "seed_url": source.seed_url,
        "allowed_hosts": '["example.test"]',
        "allowed_path_prefixes": '{"example.test":["/parts"]}',
        "adapter_config": '{"container_selector":"main","link_selector":"a","manufacturer_text":"Test brand"}',
        "min_interval_seconds": 2,
        "rights_reference": "Offline workflow only",
        "metadata_allowed": "on",
        "approve_now": "on",
    }
    add = reverse("admin:catalog_ingestionsource_add")
    invalid_new = client.post(add, {**data, "slug": "new-source", "enabled": "on"})
    assert invalid_new.status_code == 200
    assert (
        "Новый источник сначала сохраняется выключенным."
        in invalid_new.context["adminform"].form.errors["enabled"]
    )
    assert client.post(path, data).status_code == 302
    source.refresh_from_db()
    assert not source.enabled and not source.approved_at
    assert client.post(path, data).status_code == 302
    source.refresh_from_db()
    assert source.enabled and source.approved_by_id == operator.pk
