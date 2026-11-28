from __future__ import annotations

from typing import Any, ClassVar
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.base_user import BaseUserManager
from django.contrib.auth.models import AbstractUser
from django.core.validators import RegexValidator
from django.db import models
from django.db.models.functions import Lower


class UserManager(BaseUserManager["User"]):
    use_in_migrations = True

    def get_by_natural_key(self, username: str | None) -> User:
        return self._matching_email(username).get()

    async def aget_by_natural_key(self, username: str | None) -> User:
        return await self._matching_email(username).aget()

    def _matching_email(self, username: str | None) -> models.QuerySet[User]:
        email = (username or "").strip()
        if not email:
            raise self.model.DoesNotExist
        # Use the same case-folding expression as the unique index.
        return self.alias(email_ci=Lower("email")).filter(email_ci=Lower(models.Value(email)))

    def create_user(self, email: str, password: str | None = None, **extra_fields: Any) -> User:
        email = self.normalize_email(email.strip()).lower()
        if not email:
            raise ValueError("Укажите email.")
        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(
        self, email: str, password: str | None = None, **extra_fields: Any
    ) -> User:
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        if extra_fields["is_staff"] is not True or extra_fields["is_superuser"] is not True:
            raise ValueError("Суперпользователю нужны is_staff=True и is_superuser=True.")
        return self.create_user(email, password, **extra_fields)


class User(AbstractUser):
    # Django removes inherited abstract fields that are overridden with None.
    username = None  # type: ignore[assignment]
    email = models.EmailField("email", unique=True)
    verified_at = models.DateTimeField("email подтверждён", null=True, blank=True, editable=False)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS: ClassVar[list[str]] = []

    objects: ClassVar[UserManager] = UserManager()  # type: ignore[assignment]

    class Meta:
        verbose_name = "пользователь"
        verbose_name_plural = "пользователи"
        constraints = [
            models.UniqueConstraint(Lower("email"), name="accounts_user_email_ci_unique"),
        ]

    def clean(self) -> None:
        super().clean()
        self.email = self.email.lower()


class PendingRegistration(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    email = models.EmailField(unique=True)


class MachineInstance(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="fleet",
        verbose_name="владелец",
    )
    machine_model = models.ForeignKey(
        "catalog.MachineModel", on_delete=models.PROTECT, verbose_name="модель техники"
    )
    name = models.CharField("название в моём парке", max_length=120, blank=True)
    serial = models.CharField("серийный номер", max_length=100, blank=True)
    created_at = models.DateTimeField("добавлена", auto_now_add=True)
    updated_at = models.DateTimeField("изменена", auto_now=True)

    class Meta:
        verbose_name = "машина в парке"
        verbose_name_plural = "машины в парке"
        ordering = ["-created_at", "pk"]

    def __str__(self) -> str:
        return self.name or str(self.machine_model)


class Organization(models.Model):
    class Kind(models.TextChoices):
        FARM = "farm", "Хозяйство"
        SELLER = "seller", "Поставщик"
        WORKSHOP = "workshop", "Мастерская"
        OTHER = "other", "Другая организация"

    class Status(models.TextChoices):
        PENDING = "pending", "Ожидает проверки"
        VERIFIED = "verified", "Проверена"
        SUSPENDED = "suspended", "Приостановлена"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    legal_name = models.CharField("юридическое наименование", max_length=255)
    inn = models.CharField(
        "ИНН",
        max_length=12,
        blank=True,
        validators=[RegexValidator(r"\A(?:[0-9]{10}|[0-9]{12})\Z", "Укажите 10 или 12 цифр.")],
    )
    kind = models.CharField("тип", max_length=16, choices=Kind.choices)
    region = models.CharField("регион", max_length=100)
    status = models.CharField(
        "статус", max_length=16, choices=Status.choices, default=Status.PENDING
    )
    public_contacts = models.CharField("контакты для публикации", max_length=255, blank=True)
    created_at = models.DateTimeField("создана", auto_now_add=True)
    updated_at = models.DateTimeField("изменена", auto_now=True)

    class Meta:
        verbose_name = "организация"
        verbose_name_plural = "организации"
        ordering = ["legal_name", "pk"]

    def __str__(self) -> str:
        return self.legal_name


class Membership(models.Model):
    class Role(models.TextChoices):
        CUSTOMER = "customer", "Клиент"
        SELLER = "seller", "Продавец"
        WORKSHOP = "workshop", "Мастерская"
        ENGINEER = "engineer", "Инженер"

    class Status(models.TextChoices):
        INVITED = "invited", "Приглашено"
        ACTIVE = "active", "Активно"
        REVOKED = "revoked", "Отозвано"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, verbose_name="пользователь"
    )
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, verbose_name="организация"
    )
    role = models.CharField("роль", max_length=16, choices=Role.choices)
    status = models.CharField(
        "статус", max_length=16, choices=Status.choices, default=Status.INVITED
    )
    created_at = models.DateTimeField("создано", auto_now_add=True)
    updated_at = models.DateTimeField("изменено", auto_now=True)

    class Meta:
        verbose_name = "членство"
        verbose_name_plural = "членство в организациях"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "organization", "role"], name="accounts_membership_unique_role"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.organization} — {self.get_role_display()}"
