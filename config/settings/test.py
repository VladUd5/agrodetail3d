from .base import *  # noqa: F403

SECRET_KEY = "django-insecure-test-only-agrodetail3d"
ALLOWED_HOSTS = ["testserver", "localhost", "127.0.0.1"]
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
ACCOUNT_EMAIL_ORIGIN = "http://testserver"
