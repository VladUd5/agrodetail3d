from os import environ
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.http.request import validate_host

from .base import *  # noqa: F403
from .base import DATABASES as BASE_DATABASES


def required(name: str) -> str:
    value = environ.get(name, "").strip()
    if not value:
        raise ImproperlyConfigured(f"Set {name} for production.")
    return value


SECRET_KEY = required("DJANGO_SECRET_KEY")
ALLOWED_HOSTS = [
    host.strip() for host in required("DJANGO_ALLOWED_HOSTS").split(",") if host.strip()
]
if not ALLOWED_HOSTS or "*" in ALLOWED_HOSTS:
    raise ImproperlyConfigured("Set specific hosts in DJANGO_ALLOWED_HOSTS.")

ACCOUNT_EMAIL_ORIGIN = required("DJANGO_PUBLIC_ORIGIN").rstrip("/")
origin = urlsplit(ACCOUNT_EMAIL_ORIGIN)
if (
    origin.scheme != "https"
    or not origin.hostname
    or not validate_host(origin.hostname, ALLOWED_HOSTS)
    or origin.username is not None
    or origin.path
    or origin.query
    or origin.fragment
):
    raise ImproperlyConfigured("Set DJANGO_PUBLIC_ORIGIN to the public HTTPS origin.")

EMAIL_HOST = environ.get("DJANGO_EMAIL_HOST", "localhost")
EMAIL_PORT = int(environ.get("DJANGO_EMAIL_PORT", "587"))
EMAIL_HOST_USER = environ.get("DJANGO_EMAIL_USER", "")
EMAIL_HOST_PASSWORD = environ.get("DJANGO_EMAIL_PASSWORD", "")
DEFAULT_FROM_EMAIL = environ.get("DJANGO_FROM_EMAIL", "webmaster@localhost")
EMAIL_USE_TLS = True

DATABASES = {
    "default": {
        **BASE_DATABASES["default"],
        "NAME": required("POSTGRES_DB"),
        "USER": required("POSTGRES_USER"),
        "PASSWORD": required("POSTGRES_PASSWORD"),
        "HOST": required("POSTGRES_HOST"),
    },
}

SECURE_SSL_REDIRECT = True
SECURE_HSTS_SECONDS = 31536000
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
