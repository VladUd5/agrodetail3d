import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, transaction


@pytest.mark.django_db
def test_email_is_the_login_identifier(client):
    user = get_user_model().objects.create_user(
        email="Demo@Example.test", password="synthetic-test-password"
    )

    assert user.email == "demo@example.test"
    assert client.login(email="DEMO@example.test", password="synthetic-test-password")


@pytest.mark.django_db
def test_postgres_rejects_duplicate_email_even_if_case_differs():
    users = get_user_model().objects
    users.create(email="demo@example.test")

    with pytest.raises(IntegrityError), transaction.atomic():
        users.create(email="DEMO@example.test")


@pytest.mark.django_db
def test_email_lookup_does_not_merge_distinct_unicode_domains(client):
    users = get_user_model().objects
    password = "synthetic-test-password"
    users.create_user(email="demo@ος.example.test", password=password)
    users.create_user(email="demo@οσ.example.test")

    assert client.login(email="demo@ος.example.test", password=password)


@pytest.mark.django_db
def test_createsuperuser_can_open_user_admin(client, monkeypatch):
    monkeypatch.setenv("DJANGO_SUPERUSER_PASSWORD", "synthetic-test-password")
    call_command("createsuperuser", email="admin@example.test", interactive=False, verbosity=0)

    assert client.login(email="admin@example.test", password="synthetic-test-password")
    for path in ("/admin/accounts/user/", "/admin/accounts/user/add/"):
        assert client.get(path).status_code == 200


@pytest.mark.django_db
def test_admin_add_form_creates_user_without_privileges(admin_client):
    password = "different-synthetic-password"
    response = admin_client.post(
        "/admin/accounts/user/add/",
        {
            "email": "New.User@Example.test",
            "usable_password": "true",
            "password1": password,
            "password2": password,
            "_save": "1",
        },
    )

    assert response.status_code == 302
    user = get_user_model().objects.get(email="new.user@example.test")
    assert user.check_password(password)
    assert not user.is_staff
    assert not user.is_superuser
