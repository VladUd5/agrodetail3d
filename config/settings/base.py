from os import environ
from pathlib import Path

from config.logging import LOGGING as ACCOUNT_LOGGING

BASE_DIR = Path(__file__).resolve().parents[2]

DEBUG = False
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "apps.accounts.apps.AccountsConfig",
    "apps.catalog.apps.CatalogConfig",
    "apps.marketplace.apps.MarketplaceConfig",
    "apps.files",
    "apps.requests",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": environ.get("POSTGRES_DB", "agrodetail3d"),
        "USER": environ.get("POSTGRES_USER", "agrodetail3d"),
        "PASSWORD": environ.get("POSTGRES_PASSWORD", ""),
        "HOST": environ.get("POSTGRES_HOST", "127.0.0.1"),
        "PORT": environ.get("POSTGRES_PORT", "5432"),
        "OPTIONS": {"connect_timeout": 3},
    },
}

AUTH_USER_MODEL = "accounts.User"
LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "accounts:dashboard"
REGISTRATION_TOKEN_TIMEOUT = 24 * 60 * 60
PASSWORD_RESET_TIMEOUT = 60 * 60
EMAIL_TIMEOUT = 5
LOGGING = ACCOUNT_LOGGING

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": f"django.contrib.auth.password_validation.{validator}"}
    for validator in (
        "UserAttributeSimilarityValidator",
        "MinimumLengthValidator",
        "CommonPasswordValidator",
        "NumericPasswordValidator",
    )
]

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LANGUAGE_CODE = "ru"
TIME_ZONE = "Europe/Moscow"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
CATALOG_INGESTION_PRIVATE_ROOT = Path(
    environ.get("CATALOG_INGESTION_PRIVATE_ROOT", BASE_DIR / "private" / "catalog-ingestion")
)

FILE_ASSET_PRIVATE_ROOT = Path(
    environ.get("FILE_ASSET_PRIVATE_ROOT", BASE_DIR / "private" / "file-assets")
)
FILE_ASSET_LINK_SECONDS = 300
FILE_ASSET_OWNER_MAX_COUNT = 100
FILE_ASSET_OWNER_MAX_BYTES = 100 * 1024**2
FILE_ASSET_OWNER_UPLOADS_PER_MINUTE = 10
FILE_ASSET_TOTAL_MAX_COUNT = 10_000
FILE_ASSET_TOTAL_MAX_BYTES = 2 * 1024**3

X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "strict-origin"
