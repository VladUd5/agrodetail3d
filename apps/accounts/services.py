import logging
from uuid import UUID

from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.core.signing import BadSignature, TimestampSigner
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from .models import PendingRegistration, User

logger = logging.getLogger(__name__)


def _send_link(email: str, subject: str, template: str, path: str) -> None:
    url = f"{settings.ACCOUNT_EMAIL_ORIGIN}{path}"
    body = render_to_string(template, {"url": url})
    try:
        send_mail(subject, body, None, [email])
    except OSError:
        # The backend exception may contain the recipient or SMTP details.
        logger.warning("Не удалось доставить письмо для учётной записи.")


def _account_for_email(email: str) -> User | None:
    try:
        return User.objects.get_by_natural_key(email)
    except User.DoesNotExist:
        return None


def _registration_signer() -> TimestampSigner:
    return TimestampSigner(salt="accounts.registration")


def request_registration(email: str) -> None:
    email = User.objects.normalize_email(email).lower()
    if _account_for_email(email) is not None:
        return

    registration, _ = PendingRegistration.objects.get_or_create(email=email)
    token = _registration_signer().sign(registration.pk.hex)
    _send_link(
        email,
        "Подтверждение email — АгроДеталь 3D",
        "accounts/email/registration.txt",
        reverse("accounts:registration-confirm", kwargs={"token": token}),
    )


def _registration_id(token: str) -> UUID | None:
    try:
        value = _registration_signer().unsign(token, max_age=settings.REGISTRATION_TOKEN_TIMEOUT)
        return UUID(value)
    except (BadSignature, ValueError):
        return None


def pending_registration(token: str) -> PendingRegistration | None:
    registration_id = _registration_id(token)
    if registration_id is None:
        return None
    return PendingRegistration.objects.filter(pk=registration_id).first()


@transaction.atomic
def complete_registration(token: str, password: str) -> bool:
    registration_id = _registration_id(token)
    if registration_id is None:
        return False

    registration = (
        PendingRegistration.objects.select_for_update().filter(pk=registration_id).first()
    )
    if registration is None or _registration_id(token) is None:
        return False

    try:
        with transaction.atomic():
            User.objects.create_user(
                email=registration.email, password=password, verified_at=timezone.now()
            )
    except IntegrityError:
        # Administrative provisioning may have claimed the address after link issuance.
        if _account_for_email(registration.email) is None:
            raise
        return False

    registration.delete()
    return True


def request_password_reset(email: str) -> None:
    user = _account_for_email(email)
    if user is None or not user.is_active or not user.has_usable_password():
        return

    path = reverse(
        "accounts:password-reset-confirm",
        kwargs={
            "uidb64": urlsafe_base64_encode(force_bytes(user.pk)),
            "token": default_token_generator.make_token(user),
        },
    )
    _send_link(
        user.email,
        "Восстановление пароля — АгроДеталь 3D",
        "accounts/email/password_reset.txt",
        path,
    )
