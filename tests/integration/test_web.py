from unittest.mock import patch

import pytest
from django.db import OperationalError


@pytest.mark.django_db
def test_health_when_postgres_is_available(client):
    response = client.get("/health/")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["Cache-Control"] == "no-store"


def test_health_does_not_disclose_database_error(client):
    with patch("django.db.connection.cursor", side_effect=OperationalError("internal detail")):
        response = client.get("/health/")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    ("path", "status", "heading"),
    [
        ("/", 200, "АгроДеталь 3D"),
        ("/not-found/", 404, "Страница не найдена"),
    ],
)
def test_public_pages_use_russian_layout(client, path, status, heading):
    response = client.get(path)

    assert response.status_code == status
    html = response.content.decode()
    assert '<html lang="ru">' in html
    assert '<main id="main-content"' in html
    assert "<footer" in html
    assert heading in html


def test_server_error_hides_internal_details(client, settings):
    from django.urls import path

    from config import urls

    def broken_view(request):
        raise RuntimeError("internal detail")

    class ErrorTestURLConf:
        urlpatterns = [*urls.urlpatterns, path("broken/", broken_view)]

    settings.ROOT_URLCONF = ErrorTestURLConf
    client.raise_request_exception = False

    response = client.get("/broken/")

    assert response.status_code == 500
    assert "Временная ошибка" in response.content.decode()
    assert b"internal detail" not in response.content
