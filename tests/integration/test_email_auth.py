import re
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from urllib.parse import urlsplit

import pytest
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.forms import SetPasswordForm
from django.db import connections
from django.test import Client

from apps.accounts.models import User

pytestmark = pytest.mark.django_db

EMAIL = "customer@example.test"
PASSWORD = "violet-copper-field-72"
NEW_PASSWORD = "silver-water-grain-83"
REGISTER = "/account/register/"
LOGIN = "/account/login/"
LOGOUT = "/account/logout/"
RESET = "/account/password/reset/"
EMAIL_SENT = "/account/email-sent/"
PASSWORD_READY = "/account/password-ready/"


def link_in(message):
    match = re.search(r"https?://\S+", message.body)
    assert match
    url = urlsplit(match.group())
    assert url.netloc == "testserver"
    return url.path


def set_password(client, path, password=PASSWORD):
    return client.post(path, {"new_password1": password, "new_password2": password})


def test_registration_requires_email_before_choosing_password(client, mailoutbox):
    assert client.get(REGISTER).status_code == 200
    response = client.post(REGISTER, {"email": "Customer@Example.test", "password": "not-used"})
    assert response.status_code == 302
    assert response.url == EMAIL_SENT
    assert not User.objects.filter(email=EMAIL).exists()
    assert mailoutbox[0].to == [EMAIL]

    path = link_in(mailoutbox[0])
    assert client.get(path).status_code == 200
    assert not User.objects.filter(email=EMAIL).exists()

    response = set_password(client, path)
    assert response.url == PASSWORD_READY
    user = User.objects.get(email=EMAIL)
    assert user.verified_at is not None
    assert user.check_password(PASSWORD)
    assert not user.is_staff and not user.is_superuser

    assert set_password(client, path, NEW_PASSWORD).status_code == 200
    user.refresh_from_db()
    assert user.check_password(PASSWORD)


def test_registration_retry_does_not_invalidate_original_link(client, mailoutbox):
    for _ in range(2):
        assert client.post(REGISTER, {"email": EMAIL}).url == EMAIL_SENT
    assert len(mailoutbox) == 2

    assert set_password(client, link_in(mailoutbox[0])).url == PASSWORD_READY
    assert set_password(client, link_in(mailoutbox[1]), NEW_PASSWORD).status_code == 200
    assert User.objects.get(email=EMAIL).check_password(PASSWORD)


def test_expired_registration_link_cannot_create_user(client, mailoutbox, settings):
    client.post(REGISTER, {"email": EMAIL})
    path = link_in(mailoutbox[0])
    settings.REGISTRATION_TOKEN_TIMEOUT = -1

    assert set_password(client, path).status_code == 200
    assert not User.objects.filter(email=EMAIL).exists()


def test_registration_does_not_duplicate_or_modify_existing_account(client, mailoutbox):
    user = User.objects.create_user(email=EMAIL, password=PASSWORD)
    for email in ("Customer@Example.test", "unknown@example.test"):
        response = client.post(REGISTER, {"email": email}, follow=True)
        assert response.redirect_chain == [(EMAIL_SENT, 302)]
        assert response.status_code == 200
    assert len(mailoutbox) == 1
    assert mailoutbox[0].to == ["unknown@example.test"]
    user.refresh_from_db()
    assert user.check_password(PASSWORD)


def test_login_preserves_existing_account_and_rejects_external_redirect(client):
    User.objects.create_user(email=EMAIL, password=PASSWORD)
    response = client.post(
        LOGIN,
        {
            "username": "CUSTOMER@example.test",
            "password": PASSWORD,
            "next": "https://elsewhere.test/",
        },
    )
    assert response.url == "/account/"
    assert SESSION_KEY in client.session
    assert client.get(LOGOUT).status_code == 405
    assert SESSION_KEY in client.session
    assert client.post(LOGOUT).url == "/"
    assert SESSION_KEY not in client.session


def test_login_failure_is_same_for_wrong_password_and_unknown_user(client):
    User.objects.create_user(email=EMAIL, password=PASSWORD)
    errors = []
    for email in (EMAIL, "unknown@example.test"):
        response = client.post(LOGIN, {"username": email, "password": NEW_PASSWORD})
        assert response.status_code == 200 and SESSION_KEY not in client.session
        errors.append(response.context["form"].non_field_errors())
    assert errors[0] == errors[1]


def test_reset_response_is_generic_and_only_eligible_account_gets_email(client, mailoutbox):
    User.objects.create_user(email=EMAIL, password=PASSWORD)
    User.objects.create_user(email="disabled@example.test", password=PASSWORD, is_active=False)
    User.objects.create_user(email="unusable@example.test")
    for email in (EMAIL, "missing@example.test", "disabled@example.test", "unusable@example.test"):
        response = client.post(RESET, {"email": email}, follow=True)
        assert response.redirect_chain == [(EMAIL_SENT, 302)]
        assert response.status_code == 200
    assert len(mailoutbox) == 1 and mailoutbox[0].to == [EMAIL]


def test_reset_link_can_only_change_password_once(client, mailoutbox):
    user = User.objects.create_user(email=EMAIL, password=PASSWORD)
    second = Client()
    assert second.login(email=EMAIL, password=PASSWORD)
    client.post(RESET, {"email": EMAIL})
    path = link_in(mailoutbox[0])

    confirm = client.get(path).url
    assert confirm.endswith("/set-password/")
    assert second.get(path).headers["Location"] == confirm
    assert set_password(client, confirm, NEW_PASSWORD).url == PASSWORD_READY
    assert set_password(second, confirm).status_code == 200
    assert client.get(path).status_code == 200
    assert second.get("/account/organizations/").status_code == 404

    user.refresh_from_db()
    assert user.check_password(NEW_PASSWORD)
    assert client.post(LOGIN, {"username": EMAIL, "password": NEW_PASSWORD}).status_code == 302


def test_expired_reset_link_does_not_replace_password(client, mailoutbox, settings):
    user = User.objects.create_user(email=EMAIL, password=PASSWORD)
    client.post(RESET, {"email": EMAIL})
    path = link_in(mailoutbox[0])
    confirm = client.get(path).url
    settings.PASSWORD_RESET_TIMEOUT = -1

    assert set_password(client, confirm, NEW_PASSWORD).status_code == 200
    user.refresh_from_db()
    assert user.check_password(PASSWORD)


@pytest.mark.django_db(transaction=True)
def test_concurrent_reset_submissions_have_one_winner(client, mailoutbox, monkeypatch):
    user = User.objects.create_user(email=EMAIL, password=PASSWORD)
    client.post(RESET, {"email": EMAIL})
    path = link_in(mailoutbox[0])
    browsers = [Client(), Client()]
    for browser in browsers:
        confirm = browser.get(path).headers["Location"]

    original_clean = SetPasswordForm.clean
    barrier = Barrier(2, timeout=10)

    def clean_together(form):
        result = original_clean(form)
        barrier.wait()
        return result

    monkeypatch.setattr(SetPasswordForm, "clean", clean_together)

    def submit(browser, password):
        try:
            return set_password(browser, confirm, password).status_code, password
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(submit, browsers, [NEW_PASSWORD, "yellow-grain-market-57"]))

    assert sorted(status for status, _ in responses) == [200, 302]
    user.refresh_from_db()
    assert user.check_password(next(password for status, password in responses if status == 302))


@pytest.mark.parametrize("path", [REGISTER, LOGIN, LOGOUT, RESET])
def test_public_auth_posts_require_csrf(path):
    assert Client(enforce_csrf_checks=True).post(path).status_code == 403


def test_https_form_can_use_origin_only_referer_for_csrf():
    client = Client(enforce_csrf_checks=True)
    page = client.get(REGISTER, secure=True)
    assert page.headers["Referrer-Policy"] == "strict-origin"

    fields = {"email": EMAIL, "csrfmiddlewaretoken": client.cookies["csrftoken"].value}
    assert (
        client.post(REGISTER, fields, secure=True, HTTP_REFERER="https://other.test/").status_code
        == 403
    )
    assert (
        client.post(REGISTER, fields, secure=True, HTTP_REFERER="https://testserver/").status_code
        == 302
    )
