from os import environ

from .base import *  # noqa: F403
from .base import BASE_DIR

DEBUG = environ.get("DJANGO_DEBUG", "1") == "1"
SECRET_KEY = environ.get("DJANGO_SECRET_KEY", "django-insecure-local-dev-only-agrodetail3d")
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"]
EMAIL_BACKEND = "django.core.mail.backends.filebased.EmailBackend"
EMAIL_FILE_PATH = BASE_DIR / ".dev-mail"
ACCOUNT_EMAIL_ORIGIN = f"http://127.0.0.1:{environ.get('APP_PORT', '8000')}"
