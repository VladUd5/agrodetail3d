import base64

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from apps.files.models import FileAsset

pytestmark = pytest.mark.django_db
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+bamsAAAAASUVORK5CYII="
)


@pytest.fixture
def owner(client, settings, tmp_path):
    settings.FILE_ASSET_PRIVATE_ROOT = tmp_path / "private"
    user = get_user_model().objects.create_user(email="file-owner@example.test")
    client.force_login(user)
    return user


def upload(client, content=PNG, name="part.png", mime="image/png", purpose="photo"):
    return client.post(
        reverse("files:upload"),
        {"purpose": purpose, "file": SimpleUploadedFile(name, content, content_type=mime)},
    )


def test_ready_file_can_be_downloaded_only_by_owner(client, owner, settings):
    response = upload(client)
    assert response.status_code == 201
    body = response.json()
    asset = FileAsset.objects.get(pk=body["id"])
    assert asset.owner == owner
    assert asset.scan_status == FileAsset.ScanStatus.READY
    assert asset.visibility == FileAsset.Visibility.PRIVATE
    assert asset.size == len(PNG)
    assert "object_key" not in body
    assert (settings.FILE_ASSET_PRIVATE_ROOT / asset.object_key).read_bytes() == PNG
    result = client.get(body["download_url"])
    assert result.status_code == 200
    assert b"".join(result.streaming_content) == PNG
    assert result["Content-Disposition"].startswith("attachment")
    assert "no-store" in result["Cache-Control"]
    client.logout()
    assert client.get(body["download_url"]).status_code == 404
    staff = get_user_model().objects.create_superuser(email="file-staff@example.test")
    client.force_login(staff)
    assert client.get(body["download_url"]).status_code == 404
    assert client.get(reverse("files:detail", args=[asset.pk])).status_code == 404


@pytest.mark.parametrize(
    ("content", "name", "mime", "purpose", "status"),
    [
        (b"<html>invalid</html>", "photo.png", "image/png", "photo", 400),
        (PNG[:8], "photo.png", "image/png", "photo", 400),
        (PNG, "photo.jpg", "image/png", "photo", 400),
        (PNG, "photo.png", "image/png", "document", 400),
        (PNG, "photo.png", "image/png", "arbitrary", 400),
        (PNG, "photo.png", "image/svg+xml", "photo", 400),
        (b"x" * (10 * 1024 * 1024 + 1), "photo.png", "image/png", "photo", 413),
    ],
)
def test_invalid_upload_does_not_leave_assets(
    client, owner, settings, content, name, mime, purpose, status
):
    assert upload(client, content, name, mime, purpose).status_code == status
    assert not FileAsset.objects.exists()
    assert not settings.FILE_ASSET_PRIVATE_ROOT.exists()


def test_expired_tampered_or_quarantined_links_are_rejected(client, owner, settings):
    body = upload(client).json()
    url = body["download_url"]
    bare_url = reverse("files:download", args=[body["id"]])
    assert client.get(bare_url).status_code == 404
    assert client.get(url + "x").status_code == 404
    settings.FILE_ASSET_LINK_SECONDS = -1
    assert client.get(url).status_code == 404
    settings.FILE_ASSET_LINK_SECONDS = 300
    FileAsset.objects.filter(pk=body["id"]).update(scan_status=FileAsset.ScanStatus.QUARANTINED)
    assert client.get(url).status_code == 404
    assert "download_url" not in client.get(reverse("files:detail", args=[body["id"]])).json()


def test_upload_requires_active_session_and_csrf(client, owner):
    from django.test import Client

    secure_client = Client(enforce_csrf_checks=True)
    secure_client.force_login(owner)
    assert upload(secure_client).status_code == 403
    owner.is_active = False
    owner.save(update_fields=["is_active"])
    assert upload(client).status_code == 401


def test_document_upload_and_link_reissue(client, owner):
    # Minimal PDF 1.4 with an empty pages tree and a computed cross-reference.
    header = b"%PDF-1.4\n"
    catalog = b"1 0 obj <</Type /Catalog /Pages 2 0 R>> endobj\n"
    pages = b"2 0 obj <</Type /Pages /Kids [] /Count 0>> endobj\n"
    offset = len(header + catalog + pages)
    pdf = (
        header
        + catalog
        + pages
        + f"xref\n0 3\n0000000000 65535 f \n{len(header):010} 00000 n \n".encode()
        + f"{len(header + catalog):010} 00000 n \n".encode()
        + f"trailer\n<</Root 1 0 R /Size 3>>\nstartxref\n{offset}\n%%EOF\n".encode()
    )
    created = upload(client, pdf, "drawing.PDF", "application/pdf", "document")
    assert created.status_code == 201
    detail = client.get(reverse("files:detail", args=[created.json()["id"]]))
    download = client.get(detail.json()["download_url"])
    assert download.status_code == 200
    assert download["Content-Type"] == "application/pdf"
    assert b"".join(download.streaming_content) == pdf


def test_storage_failure_does_not_leave_ready_asset(client, owner, settings, monkeypatch):
    original_save = FileAsset.save

    def broken_save(self, *args, **kwargs):
        if self.scan_status == FileAsset.ScanStatus.READY:
            raise OSError("synthetic storage failure")
        return original_save(self, *args, **kwargs)

    monkeypatch.setattr(FileAsset, "save", broken_save)
    assert upload(client).status_code == 503
    assert not FileAsset.objects.exists()
    assert not list(settings.FILE_ASSET_PRIVATE_ROOT.iterdir())


def test_download_token_is_not_logged():
    from logging import LogRecord

    from config.logging import RedactAccountLinks

    url = "/api/v1/files/5ce154df-6f1c-4513-838f-edda6c4e636f/download/?token=not-a-real-secret"
    record = LogRecord("django.server", 20, "", 0, '"GET %s HTTP/1.1" 200 24', (url,), None)
    assert RedactAccountLinks().filter(record)
    assert "not-a-real-secret" not in record.getMessage()
    assert "download/?[скрыто]" in record.getMessage()


def test_upload_respects_owner_and_shared_storage_caps(client, owner, settings):
    settings.FILE_ASSET_OWNER_MAX_BYTES = len(PNG)
    settings.FILE_ASSET_TOTAL_MAX_COUNT = 2
    assert upload(client).status_code == 201
    assert upload(client).json()["code"] == "storage_quota_exceeded"
    users = get_user_model().objects
    client.force_login(users.create_user(email="file-second@example.test"))
    assert upload(client).status_code == 201
    client.force_login(users.create_user(email="file-third@example.test"))
    assert upload(client).status_code == 409
    assert FileAsset.objects.count() == 2
    assert len(list(settings.FILE_ASSET_PRIVATE_ROOT.iterdir())) == 2


def test_upload_rate_limit(client, owner, settings):
    settings.FILE_ASSET_OWNER_UPLOADS_PER_MINUTE = 1
    assert upload(client).status_code == 201
    response = upload(client)
    assert response.status_code == 429
    assert response["Retry-After"] == "60"
    assert FileAsset.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_uploads_cannot_exceed_shared_quota(settings, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections
    from django.test import Client

    settings.FILE_ASSET_PRIVATE_ROOT = tmp_path / "private"
    settings.FILE_ASSET_TOTAL_MAX_BYTES = len(PNG)
    users = [
        get_user_model().objects.create_user(email=f"file-race-{i}@example.test") for i in range(2)
    ]
    ready = Barrier(2)

    def send(user):
        try:
            client = Client()
            client.force_login(user)
            ready.wait(timeout=5)
            return upload(client).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(send, users)) == [201, 409]
    assert FileAsset.objects.count() == 1
    assert len(list(settings.FILE_ASSET_PRIVATE_ROOT.iterdir())) == 1
