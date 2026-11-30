from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import MachineInstance
from apps.catalog.models import Category, MachineModel, Manufacturer, Part
from apps.files.models import FileAsset
from apps.requests.models import Request, RequestAttachment

pytestmark = pytest.mark.django_db


@pytest.fixture
def context(client):
    users = get_user_model().objects
    owner = users.create_user(email="request-owner@example.test")
    other = users.create_superuser(email="request-staff@example.test")
    brand = Manufacturer.objects.create(name="Демо: завод заявок")
    model = MachineModel.objects.create(
        manufacturer=brand, name="Демо: Т-18", machine_type="трактор"
    )
    machine = MachineInstance.objects.create(owner=owner, machine_model=model)
    foreign_machine = MachineInstance.objects.create(owner=other, machine_model=model)
    category = Category.objects.create(name="Демо: категория заявок", slug="demo-request")
    part = Part.objects.create(
        name="Демо: втулка",
        manufacturer=brand,
        category=category,
        part_no="REQ-1",
        source="Демо: паспорт",
        publication_state=Part.PublicationState.PUBLISHED,
        risk_level=Part.RiskLevel.REVIEW,
    )
    client.force_login(owner)
    return owner, other, machine, foreign_machine, part


def asset_for(owner, purpose="document", status="ready"):
    from uuid import uuid4

    asset_id = uuid4()
    return FileAsset.objects.create(
        id=asset_id,
        object_key=asset_id.hex,
        owner=owner,
        purpose=purpose,
        content_type="application/pdf" if purpose == "document" else "image/png",
        size=100,
        sha256="a" * 64,
        scan_status=status,
    )


def submit(client, branch="unknown", **overrides):
    return client.post(
        reverse("requests:create"),
        {
            "branch": branch,
            "description": "Демо: описание задачи",
            "region": "Демо: область",
            "quantity": 2,
            **overrides,
        },
    )


@pytest.mark.parametrize("branch", ["unknown", "known", "drawing"])
def test_three_request_branches(client, context, branch):
    owner, _, machine, _, part = context
    fields = {"machine": machine.pk}
    if branch == "known":
        fields["part"] = part.pk
    if branch == "drawing":
        fields["attachments"] = [asset_for(owner).pk]
    response = submit(client, branch, **fields)
    assert response.status_code == 302
    saved = Request.objects.get()
    assert saved.customer == owner and saved.machine == machine
    assert saved.status == Request.Status.DRAFT
    assert saved.branch == branch
    if branch == "known":
        assert saved.part == part and saved.risk_level == Part.RiskLevel.REVIEW
    else:
        assert saved.part is None and saved.risk_level == Part.RiskLevel.UNKNOWN
    assert RequestAttachment.objects.filter(request=saved).count() == ("attachments" in fields)
    detail = client.get(response["Location"])
    assert detail.status_code == 200
    assert "no-store" in detail["Cache-Control"]


@pytest.mark.parametrize(
    ("branch", "overrides", "error_field"),
    [
        ("", {}, "branch"),
        ("known", {}, "part"),
        ("drawing", {}, "attachments"),
        ("unknown", {"description": " "}, "description"),
        ("unknown", {"region": ""}, "region"),
        ("unknown", {"quantity": 0}, "quantity"),
        ("unknown", {"deadline": "2000-01-01"}, "deadline"),
    ],
)
def test_branch_and_common_validation(client, context, branch, overrides, error_field):
    response = submit(client, branch, **overrides)
    assert response.status_code == 200
    assert response.context["form"].has_error(error_field)
    assert not Request.objects.exists()


def test_cross_owner_references_and_unpublished_parts_are_rejected(client, context):
    owner, other, _, foreign_machine, part = context
    foreign = asset_for(other)
    quarantined = asset_for(owner, status="quarantined")
    photo = asset_for(owner, purpose="photo")
    cases = [
        ("unknown", {"machine": foreign_machine.pk}, "machine"),
        ("unknown", {"part": part.pk}, "part"),
        ("drawing", {"attachments": [foreign.pk]}, "attachments"),
        ("drawing", {"attachments": [quarantined.pk]}, "attachments"),
        ("drawing", {"attachments": [photo.pk]}, "attachments"),
    ]
    for branch, fields, error in cases:
        assert submit(client, branch, **fields).context["form"].has_error(error)
    Part.objects.filter(pk=part.pk).update(publication_state=Part.PublicationState.DRAFT)
    assert submit(client, "known", part=part.pk).context["form"].has_error("part")
    assert not Request.objects.exists()
    assert not RequestAttachment.objects.exists()


def test_request_detail_and_list_are_owner_scoped_even_for_staff(client, context):
    owner, other, *_ = context
    first = submit(client, deadline=timezone.localdate() + timedelta(days=2))
    assert first.status_code == 302
    index_url = reverse("requests:list")
    assert Request.objects.get().pk in [
        record.pk for record in client.get(index_url).context["page_obj"]
    ]
    client.force_login(other)
    assert client.get(first["Location"]).status_code == 404
    assert len(client.get(index_url).context["page_obj"]) == 0
    client.logout()
    assert client.get(first["Location"]).status_code == 302


def test_uploaded_attachment_download_and_live_quarantine(client, context, settings, tmp_path):
    from base64 import b64decode

    from django.core.files.uploadedfile import SimpleUploadedFile

    settings.FILE_ASSET_PRIVATE_ROOT = tmp_path / "private"
    png = b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/"
        "x8AAwMCAO+bamsAAAAASUVORK5CYII="
    )
    uploaded = client.post(
        reverse("files:upload"),
        {
            "purpose": "photo",
            "file": SimpleUploadedFile("upload.png", png, content_type="image/png"),
        },
    )
    assert uploaded.status_code == 201
    file_id = uploaded.json()["id"]
    draft = submit(client, attachments=[file_id, file_id])
    assert draft.status_code == 302
    assert RequestAttachment.objects.filter(asset_id=file_id).count() == 1
    detail = client.get(draft["Location"])
    [(asset, link)] = detail.context["attachments"]
    assert str(asset.pk) == file_id
    result = client.get(link)
    assert b"".join(result.streaming_content) == png
    FileAsset.objects.filter(pk=file_id).update(scan_status=FileAsset.ScanStatus.QUARANTINED)
    assert client.get(link).status_code == 404
    assert not client.get(draft["Location"]).context["attachments"]


def test_attachment_limit_is_enforced_atomically(client, context):
    owner, *_ = context
    ids = [asset_for(owner).pk for _ in range(11)]
    result = submit(client, attachments=ids)
    assert result.context["form"].has_error("attachments")
    assert not Request.objects.exists()
    assert not RequestAttachment.objects.exists()
