import csv
from io import BytesIO, StringIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from test_marketplace_offers import offer_url, part
from test_provider_profiles import make_profile, seller, workshop
from test_public_catalog import context

from apps.accounts.models import Membership
from apps.marketplace.models import ImportBatch, ProductOffer, ServiceOffer
from apps.marketplace.offer_selectors import public_products, public_services

__all__ = ["context", "part", "seller", "workshop"]
pytestmark = pytest.mark.django_db

PRODUCT = "seller_sku,part_id,price_rubles,stock,lead_time_days,description".split(",")
SERVICE = (
    "service_code,title,technology,material,pricing_type,price_rubles,"
    "lead_time_days,description,limitations"
).split(",")


def upload(headers, rows, file_format="csv", delimiter=";"):
    if file_format == "xlsx":
        from openpyxl import Workbook  # type: ignore[import-untyped]

        book = Workbook()
        sheet = book.active
        sheet.append(headers)
        for row in rows:
            sheet.append(row)
        data = BytesIO()
        book.save(data)
        book.close()
        content = data.getvalue()
    else:
        data_csv = StringIO()
        writer = csv.writer(data_csv, delimiter=delimiter)
        writer.writerow(headers)
        writer.writerows(rows)
        content = data_csv.getvalue().encode("utf-8-sig")
    return SimpleUploadedFile(f"demo.{file_format}", content)


def post_upload(client, kind, profile, file):
    response = client.post(offer_url(kind, "import"), {"profile": profile.pk, "file": file})
    assert response.status_code == 302
    return ImportBatch.objects.get(pk=response.url.rstrip("/").split("/")[-1])


@pytest.mark.parametrize("kind", ["product", "service"])
@pytest.mark.parametrize("file_format", ["csv", "xlsx"])
def test_import_100_and_replay(client, seller, workshop, part, kind, file_format):
    product = kind == "product"
    provider = seller if product else workshop
    profile = make_profile(provider, "seller" if product else "workshop")
    client.force_login(provider[0])
    keys = ["000A", "000a", *(f"{i:04d}" for i in range(98))]
    demo = "Демо <script>alert(1)</script>\nстрока"
    headers, rows = (
        (PRODUCT, [[f" {key} ", str(part.pk), "10,05", 0, 2, demo] for key in keys])
        if product
        else (SERVICE, [[key, "Демо", "fdm", "", "ON_REQUEST", "", "", demo, ""] for key in keys])
    )
    model = ProductOffer if product else ServiceOffer
    public = public_products if product else public_services

    def preview():
        return post_upload(client, kind, profile, upload(headers, rows, file_format, ","))

    batch = preview()
    assert (batch.status, batch.row_count, batch.create_count) == ("READY", 100, 100)
    assert not model.objects.exists() and not public().exists()
    page = client.get(offer_url(kind, "import-preview", batch.pk))
    assert b"&lt;script&gt;" in page.content and b"<script>alert(1)</script>" not in page.content
    assert "private" in page["Cache-Control"] and "no-store" in page["Cache-Control"]
    confirm = offer_url(kind, "import-confirm", batch.pk)
    assert client.get(confirm).status_code == 405
    assert client.post(confirm, {"payload": "[]", "status": "INVALID"}).status_code == 302
    batch.refresh_from_db()
    assert batch.status == "APPLIED" and not batch.payload and batch.applied_at
    assert model.objects.count() == 100 and not public().exists()
    if product:
        assert (
            ProductOffer.objects.filter(price_minor=1005, stock=0, lead_time_days=2).count() == 100
        )
    else:
        assert ServiceOffer.objects.filter(price_minor=None, lead_time_days=None).count() == 100
    assert not model.objects.exclude(active=False, blocked=False, currency="RUB").exists()
    original = dict(model.objects.values_list("pk", "updated_at"))
    assert client.post(confirm).status_code == 302
    same = preview()
    assert (same.create_count, same.update_count, same.unchanged_count) == (0, 0, 100)
    assert client.post(offer_url(kind, "import-confirm", same.pk)).status_code == 302
    assert dict(model.objects.values_list("pk", "updated_at")) == original


def test_invalid_and_stale_batch_cannot_partially_write(client, seller, part):
    profile = make_profile(seller, "seller")
    client.force_login(seller[0])
    good = ["A", str(part.pk), "1.00", "0", "2", "Демо"]
    duplicate = [" A ", str(part.pk), "1.001", "-1", "2", ""]
    bad = post_upload(client, "product", profile, upload(PRODUCT, [good, duplicate]))
    assert bad.status == "INVALID" and bad.payload == []
    errors = set(bad.errors.values_list("row_number", "column", "code"))
    assert {(2, "seller_sku", "duplicate_key"), (3, "seller_sku", "duplicate_key")} <= errors
    assert {(3, "price_rubles"), (3, "stock")} <= {(r, c) for r, c, _ in errors}
    assert client.post(offer_url("product", "import-confirm", bad.pk)).status_code == 409
    assert not ProductOffer.objects.exists()

    stale = post_upload(client, "product", profile, upload(PRODUCT, [good]))
    part.publication_state = "DRAFT"
    part.save(update_fields=["publication_state"])
    assert client.post(offer_url("product", "import-confirm", stale.pk)).status_code == 409
    stale.refresh_from_db()
    assert stale.status == "STALE" and stale.errors.exists() and not stale.payload
    assert not ProductOffer.objects.exists()


def test_batch_uploader_kind_and_live_membership(client, seller, part, workshop):
    profile = make_profile(seller, "seller")
    client.force_login(seller[0])
    batch = post_upload(
        client, "product", profile, upload(PRODUCT, [["K", str(part.pk), "0", 0, 0, ""]])
    )
    from apps.accounts.models import User

    member = User.objects.create_user(email="demo-import-peer@example.test")
    Membership.objects.create(user=member, organization=seller[1], status="active", role="seller")
    preview = offer_url("product", "import-preview", batch.pk)
    confirm = offer_url("product", "import-confirm", batch.pk)
    client.logout()
    assert client.get(preview).status_code == 302
    client.force_login(member)
    assert client.get(preview).status_code == client.post(confirm).status_code == 404
    client.force_login(seller[0])
    assert client.get(offer_url("service", "import-preview", batch.pk)).status_code == 404
    Membership.objects.filter(user=seller[0], role="seller").update(status="revoked")
    assert client.get(preview).status_code == client.post(confirm).status_code == 404
    assert not ProductOffer.objects.exists()


def test_service_code_manual_assignment_and_scope(client, seller, workshop, admin_user):
    from django.utils import timezone
    from test_marketplace_offers import another_seller

    profile = make_profile(workshop, "workshop")
    other_profile = make_profile(another_seller(), "workshop")
    client.force_login(seller[0])
    data = {
        "profile": profile.pk,
        "title": "Демо: ремонт",
        "technology": "turning",
        "pricing_type": "FIXED",
        "price_rubles": "15",
    }
    create = offer_url("service", "create")
    for _ in range(2):
        assert client.post(create, data).status_code == 302
    old, omitted = list(ServiceOffer.objects.order_by("created_at"))
    assert old.service_code is omitted.service_code is None
    edit = offer_url("service", "edit", old.pk)
    assert client.post(edit, data | {"service_code": " 000A "}).status_code == 302
    assert client.post(edit, data | {"service_code": "new"}).status_code == 302
    assert client.post(edit, data | {"service_code": ""}).status_code == 302
    old.refresh_from_db()
    assert old.service_code == "000A"
    assert (
        "service_code"
        in client.post(create, data | {"service_code": "000A"}).context["form"].errors
    )
    ServiceOffer.objects.create(
        profile=other_profile,
        service_code="000A",
        title="Демо: чужая услуга",
        technology="turning",
        pricing_type="ON_REQUEST",
    )

    profile.status = "verified"
    profile.reviewed_by = admin_user
    profile.reviewed_at = timezone.now()
    profile.save(update_fields=["status", "reviewed_by", "reviewed_at"])
    assert client.post(offer_url("service", "publish", old.pk)).status_code == 302
    priced = ["000A", "Демо: изменённая", "turning", "", "FROM", "0", 0, "", ""]
    batch = post_upload(client, "service", profile, upload(SERVICE, [priced], "xlsx"))
    page = client.get(offer_url("service", "import-preview", batch.pk))
    assert batch.update_count == 1 and "Было: 15,00" in page.content.decode()
    assert client.post(offer_url("service", "import-confirm", batch.pk)).status_code == 302
    old.refresh_from_db()
    assert (old.service_code, old.title, old.price_minor, old.lead_time_days, old.active) == (
        "000A",
        "Демо: изменённая",
        0,
        0,
        True,
    )
    assert public_services().get().pk == old.pk
    assert ServiceOffer.objects.get(pk=omitted.pk).service_code is None
    assert ServiceOffer.objects.get(profile=other_profile).price_minor is None
    profile.organization.status = "suspended"
    profile.organization.save(update_fields=["status"])
    priced[5] = "1,20"
    next_batch = post_upload(client, "service", profile, upload(SERVICE, [priced]))
    assert client.post(offer_url("service", "import-confirm", next_batch.pk)).status_code == 302
    assert not public_services().exists()


def test_product_update_preserves_moderation_and_omitted_offer(client, seller, part, admin_user):
    from django.utils import timezone

    profile = make_profile(seller, "seller")
    reviewed_at = timezone.now()
    profile.status = "verified"
    profile.reviewed_by = admin_user
    profile.reviewed_at = reviewed_at
    profile.save(update_fields=["status", "reviewed_by", "reviewed_at"])
    blocked = ProductOffer.objects.create(
        profile=profile,
        part=part,
        seller_sku="000X",
        price_minor=123,
        stock=1,
        lead_time_days=2,
        description="Демо: убрать",
        active=True,
        blocked=True,
        block_reason="Демо: причина",
        reviewed_by=admin_user,
        reviewed_at=reviewed_at,
    )
    omitted = ProductOffer.objects.create(
        profile=profile,
        part=part,
        seller_sku="000Y",
        price_minor=300,
        stock=1,
        lead_time_days=2,
        active=True,
    )
    client.force_login(seller[0])
    batch = post_upload(
        client, "product", profile, upload(PRODUCT, [["000X", str(part.pk), "5,55", 0, 9, ""]])
    )
    assert batch.update_count == 1
    assert client.post(offer_url("product", "import-confirm", batch.pk)).status_code == 302
    blocked.refresh_from_db()
    assert (blocked.price_minor, blocked.stock, blocked.lead_time_days, blocked.description) == (
        555,
        0,
        9,
        "",
    )
    assert blocked.active and blocked.blocked
    assert (blocked.reviewed_by, blocked.reviewed_at, blocked.block_reason, blocked.currency) == (
        admin_user,
        reviewed_at,
        "Демо: причина",
        "RUB",
    )
    assert public_products().get().pk == omitted.pk
    assert ProductOffer.objects.get(pk=omitted.pk).updated_at == omitted.updated_at


@pytest.mark.parametrize(
    ("column", "value", "code"),
    [
        ("seller_sku", "", "required"),
        ("seller_sku", "0" * 101, "max_length"),
        ("part_id", "DEMO", "invalid_part"),
        ("part_id", "00000000-0000-0000-0000-000000000000", "invalid_part"),
        ("price_rubles", "", "required"),
        ("price_rubles", "NaN", "invalid"),
        ("price_rubles", "1e2", "invalid"),
        ("price_rubles", "21474836.48", "invalid"),
        ("price_rubles", "-1.50", "invalid"),
        ("lead_time_days", "", "required"),
        ("lead_time_days", "2147483648", "integer"),
        ("stock", "1.5", "integer"),
        ("stock", "1.0", "integer"),
    ],
)
def test_product_row_validation(client, seller, part, column, value, code):
    good = ["A", str(part.pk), "1.00", "0", "2", "Демо"]
    bad = good.copy()
    bad[0] = "B"
    bad[PRODUCT.index(column)] = value
    client.force_login(seller[0])
    profile = make_profile(seller, "seller")
    batch = post_upload(client, "product", profile, upload(PRODUCT, [good, bad]))
    assert batch.status == "INVALID"
    assert batch.errors.filter(row_number=3, column=column, code=code).exists()
    assert client.post(offer_url("product", "import-confirm", batch.pk)).status_code == 409
    fixed = post_upload(client, "product", profile, upload(PRODUCT, [good]))
    assert fixed.status == "READY" and not ProductOffer.objects.exists()


@pytest.mark.parametrize(
    ("column", "value", "code"),
    [
        ("service_code", "", "required"),
        ("title", "", "blank"),
        ("title", "Д" * 161, "max_length"),
        ("material", "М" * 121, "max_length"),
        ("pricing_type", "fixed", "invalid_choice"),
        ("technology", "TURNING", "invalid_choice"),
        ("price_rubles", "10.50", "unexpected_price"),
        ("lead_time_days", "-2", "integer"),
    ],
)
def test_service_row_validation(client, workshop, column, value, code):
    row = ["S", "Демо", "turning", "", "ON_REQUEST", "", "", "", ""]
    row[SERVICE.index(column)] = value
    client.force_login(workshop[0])
    batch = post_upload(client, "service", make_profile(workshop), upload(SERVICE, [row]))
    assert batch.status == "INVALID"
    assert batch.errors.filter(row_number=2, column=column, code=code).exists()
    assert not ServiceOffer.objects.exists()


def test_product_part_reassignment_and_hidden_part(client, seller, context, part):
    from test_public_catalog import make_part

    profile = make_profile(seller, "seller")
    other = make_part(context, "E109-OTHER", "Демо: другая")
    hidden = make_part(context, "E109-HIDDEN", "Демо: скрытая", publication_state="DRAFT")
    ProductOffer.objects.create(
        profile=profile,
        part=part,
        seller_sku="A",
        price_minor=25,
        stock=0,
        lead_time_days=0,
    )
    client.force_login(seller[0])
    errors = post_upload(
        client,
        "product",
        profile,
        upload(
            PRODUCT, [["A", str(other.pk), "0", 0, 0, ""], ["B", str(hidden.pk), "0", 0, 0, ""]]
        ),
    ).errors
    assert list(errors.values_list("column", "code")) == [
        ("part_id", "different_part"),
        ("part_id", "invalid_part"),
    ]
    assert str(hidden.pk) not in " ".join(errors.values_list("message", flat=True))


def test_http_csrf_foreign_profile_and_inactive_user(client, seller, part, admin_user):
    from django.test import Client
    from test_marketplace_offers import another_seller

    profile = make_profile(seller, "seller")
    foreign = make_profile(another_seller(), "seller")
    checked = Client(enforce_csrf_checks=True)
    route = offer_url("product", "import")
    checked.force_login(admin_user)
    assert checked.get(route).status_code == 404
    checked.force_login(seller[0])
    page = checked.get(route)
    assert page.status_code == 200 and "no-store" in page["Cache-Control"]
    row = ["A", str(part.pk), "1.00", "0", "2", "Демо"]

    def submit(target, **extra):
        return checked.post(route, {"profile": target.pk, "file": upload(PRODUCT, [row])}, **extra)

    assert submit(profile).status_code == 403
    token = checked.cookies["csrftoken"].value
    assert submit(foreign, HTTP_X_CSRFTOKEN=token).status_code == 404
    assert not ImportBatch.objects.exists()
    assert submit(profile, HTTP_X_CSRFTOKEN=token).status_code == 302
    batch = ImportBatch.objects.get()
    confirm = offer_url("product", "import-confirm", batch.pk)
    assert checked.post(confirm).status_code == 403
    seller[0].is_active = False
    seller[0].save(update_fields=["is_active"])
    assert checked.post(confirm, HTTP_X_CSRFTOKEN=token).status_code == 302
    assert not ProductOffer.objects.exists()


def test_expiry_cleanup_and_database_constraints(client, seller, part):
    from datetime import timedelta

    from django.core.management import call_command
    from django.db import IntegrityError, transaction
    from django.utils import timezone

    profile = make_profile(seller, "seller")
    client.force_login(seller[0])

    def preview(key):
        return post_upload(
            client, "product", profile, upload(PRODUCT, [[key, str(part.pk), "0", 0, 0, ""]])
        )

    expired = preview("A")
    applied = preview("B")
    invalid = preview("")
    ready = preview("C")
    assert client.post(offer_url("product", "import-confirm", applied.pk)).status_code == 302
    with pytest.raises(IntegrityError), transaction.atomic():
        ImportBatch.objects.filter(pk=ready.pk).update(error_count=3)
    with pytest.raises(IntegrityError), transaction.atomic():
        ImportBatch.objects.filter(pk=ready.pk).update(status="APPLIED")
    with pytest.raises(IntegrityError), transaction.atomic():
        ImportBatch.objects.filter(pk=ready.pk).update(file_sha256="!" * 64)
    ImportBatch.objects.exclude(pk=ready.pk).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert client.get(offer_url("product", "import-preview", expired.pk)).status_code == 200
    assert client.post(offer_url("product", "import-confirm", expired.pk)).status_code == 409
    assert not ProductOffer.objects.filter(seller_sku="A").exists()
    call_command("purge_expired_imports", stdout=StringIO())
    assert set(ImportBatch.objects.values_list("pk", flat=True)) == {applied.pk, ready.pk}
    assert not invalid.errors.exists()


def test_late_validation_failure_rolls_back_all_offers(client, seller, part, monkeypatch):
    from django.core.exceptions import ValidationError

    from apps.marketplace import import_services

    profile = make_profile(seller, "seller")
    client.force_login(seller[0])
    batch = post_upload(
        client,
        "product",
        profile,
        upload(PRODUCT, [[key, str(part.pk), "0", 0, 0, ""] for key in ("A", "B")]),
    )
    original = import_services.save_offer

    def late_failure(user, offer, **kwargs):
        if offer.seller_sku == "B":
            assert ProductOffer.objects.filter(seller_sku="A").exists()
            raise ValidationError("Демо: поздняя ошибка проверки.")
        original(user, offer, **kwargs)

    monkeypatch.setattr(import_services, "save_offer", late_failure)
    assert client.post(offer_url("product", "import-confirm", batch.pk)).status_code == 409
    batch.refresh_from_db()
    assert batch.status == "STALE" and not ProductOffer.objects.exists()


@pytest.mark.parametrize("moderate", [False, True])
def test_edit_or_moderation_invalidates_entire_batch(client, seller, part, moderate):
    from django.utils import timezone

    profile = make_profile(seller, "seller")
    client.force_login(seller[0])
    offer = ProductOffer.objects.create(
        profile=profile,
        part=part,
        seller_sku="B",
        price_minor=700,
        stock=1,
        lead_time_days=2,
    )
    batch = post_upload(
        client,
        "product",
        profile,
        upload(PRODUCT, [[key, str(part.pk), "0", 0, 0, ""] for key in ("A", "B")]),
    )
    if moderate:
        ProductOffer.objects.filter(pk=offer.pk).update(
            blocked=True, block_reason="Демо: причина", reviewed_at=timezone.now()
        )
    else:
        assert (
            client.post(
                offer_url("product", "edit", offer.pk),
                {
                    "part": part.pk,
                    "seller_sku": "B",
                    "price_rubles": "8",
                    "stock": 1,
                    "lead_time_days": 2,
                },
            ).status_code
            == 302
        )
    assert client.post(offer_url("product", "import-confirm", batch.pk)).status_code == 409
    assert not ProductOffer.objects.filter(seller_sku="A").exists()
    offer.refresh_from_db()
    assert offer.price_minor == (700 if moderate else 800)
    assert offer.blocked == moderate


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", ["same_batch", "different_batches", "manual_create"])
def test_concurrent_confirm_has_no_duplicates(client, seller, part, mode):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.core.exceptions import ValidationError
    from django.db import connection, connections

    from apps.marketplace.import_services import ImportConflict, confirm_import
    from apps.marketplace.offer_services import save_offer

    user, _ = seller
    profile = make_profile(seller, "seller")
    client.force_login(user)

    def preview():
        return post_upload(
            client, "product", profile, upload(PRODUCT, [["A", str(part.pk), "0", 0, 0, ""]])
        )

    batch = preview()
    other = preview() if mode == "different_batches" else batch
    barrier = Barrier(2)

    def compete(target, manual=False):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout TO '5s'")
                cursor.execute("SET statement_timeout TO '8s'")
            barrier.wait(timeout=10)
            if manual:
                save_offer(
                    user,
                    ProductOffer(
                        profile=profile,
                        part=part,
                        seller_sku="A",
                        price_minor=1234,
                        stock=1,
                        lead_time_days=1,
                    ),
                    previous_part_id=None,
                )
                return "MANUAL"
            return confirm_import(user, target).status
        except ImportConflict:
            return "STALE"
        except ValidationError as exc:
            assert "seller_sku" in exc.message_dict
            return "DUPLICATE"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(compete, batch.pk)
        second = pool.submit(compete, other.pk, mode == "manual_create")
        results = (first.result(timeout=30), second.result(timeout=30))
    assert ProductOffer.objects.count() == 1
    if mode == "manual_create":
        assert results in [("APPLIED", "DUPLICATE"), ("STALE", "MANUAL")]
        assert ProductOffer.objects.get().price_minor == (0 if results[0] == "APPLIED" else 1234)
    else:
        assert sorted(results) == (
            ["APPLIED", "APPLIED"] if mode == "same_batch" else ["APPLIED", "STALE"]
        )
        assert ImportBatch.objects.filter(status="APPLIED").count() == 1


def test_file_level_errors_are_safe_and_do_not_retain_upload(client, seller, part):
    profile = make_profile(seller, "seller")
    client.force_login(seller[0])
    url = offer_url("product", "import")
    for name, content in (("private.xls", b"private"), ("private.csv", b"x" * (2 * 1024**2 + 1))):
        response = client.post(
            url, {"profile": profile.pk, "file": SimpleUploadedFile(name, content)}
        )
        assert response.status_code == 200 and "file" in response.context["form"].errors
    assert not ImportBatch.objects.exists()

    bad = post_upload(
        client,
        "product",
        profile,
        upload(PRODUCT, [["private\0key", str(part.pk), "1", "0", "0", "Демо"]]),
    )
    assert bad.status == "INVALID" and bad.payload == []
    assert len(bad.file_sha256) == 64 and bad.errors.exists()
    assert (
        "private" not in client.get(offer_url("product", "import-preview", bad.pk)).content.decode()
    )
    assert not ProductOffer.objects.exists()


def test_free_text_is_preserved_through_preview_and_confirm(client, workshop):
    profile = make_profile(workshop)
    client.force_login(workshop[0])
    material = "  Сталь  "
    description = "  Демо: первая строка\n    вторая строка  "
    row = ["000A", "Демо", "turning", material, "ON_REQUEST", "", "", description, " \t "]
    batch = post_upload(client, "service", profile, upload(SERVICE, [row], "xlsx"))
    assert batch.status == "READY"
    values = batch.payload[0]["values"]
    assert (values["material"], values["description"], values["limitations"]) == (
        material,
        description,
        "",
    )
    assert client.post(offer_url("service", "import-confirm", batch.pk)).status_code == 302
    offer = ServiceOffer.objects.get()
    assert (offer.material, offer.description, offer.limitations) == (material, description, "")


def test_invalid_choice_does_not_retain_the_value(client, workshop):
    client.force_login(workshop[0])
    value = "Демо-не-сохранять-" * 100
    rows = [["000A", "Демо", value, "", "ON_REQUEST", "", "", "", ""]]
    batch = post_upload(client, "service", make_profile(workshop), upload(SERVICE, rows))
    assert batch.status == "INVALID" and batch.payload == []
    error = batch.errors.get(column="technology")
    assert error.code == "invalid_choice"
    assert value[:40] not in error.message
    assert not ServiceOffer.objects.exists()
