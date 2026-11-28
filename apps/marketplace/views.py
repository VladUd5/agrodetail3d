from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from apps.accounts.models import Organization

from .forms import EquipmentForm, ProfileForm
from .models import Equipment, ProviderProfile, Reviewable, ReviewStatus
from .permissions import approved_profiles, provider_organizations_for, publishable_profiles_for

private_response = cache_control(private=True, no_store=True)


def _organization(request: HttpRequest, pk: UUID, kind: str) -> Organization | None:
    allowed = provider_organizations_for(request.user, kind)
    if request.method == "POST":
        allowed = allowed.select_for_update(no_key=True, of=("self",))
    return allowed.filter(pk=pk).first()


def _profile(request: HttpRequest, organization_id: UUID, kind: str) -> ProviderProfile | None:
    profiles = ProviderProfile.objects.filter(organization_id=organization_id, kind=kind)
    if request.method == "POST":
        profiles = profiles.select_for_update(no_key=True)
    return profiles.first()


def _send_for_review(request: HttpRequest, record: Reviewable) -> None:
    if record.status in (ReviewStatus.DRAFT, ReviewStatus.REJECTED):
        record.revise(ReviewStatus.PENDING)
        record.save()
        messages.success(request, "Отправлено на проверку.")


@require_safe
@private_response
@login_required
def provider_list(request: HttpRequest) -> HttpResponse:
    return render(
        request,
        "marketplace/provider_list.html",
        {
            "seller_organizations": provider_organizations_for(
                request.user, ProviderProfile.Kind.SELLER
            ),
            "workshop_organizations": provider_organizations_for(
                request.user, ProviderProfile.Kind.WORKSHOP
            ),
        },
    )


@require_http_methods(["GET", "HEAD", "POST"])
@private_response
@login_required
@transaction.atomic
def profile_edit(request: HttpRequest, organization_id: UUID, kind: str) -> HttpResponse:
    organization = _organization(request, organization_id, kind)
    if organization is None:
        return render(request, "404.html", status=404)

    profile = _profile(request, organization.pk, kind)
    form = ProfileForm(request.POST if request.method == "POST" else None, instance=profile)
    if form.is_valid():
        if profile is None or form.has_changed():
            saved = form.save(commit=False)
            saved.organization = organization
            saved.kind = kind
            saved.revise(ReviewStatus.DRAFT)
            saved.save()
        messages.success(request, "Профиль сохранён.")
        return redirect("marketplace:profile-edit", organization_id=organization.pk, kind=kind)

    equipment = (
        profile.equipment.all()
        if profile is not None and kind == ProviderProfile.Kind.WORKSHOP
        else Equipment.objects.none()
    )
    return render(
        request,
        "marketplace/profile_edit.html",
        {
            "organization": organization,
            "kind": kind,
            "kind_label": ProviderProfile.Kind(kind).label,
            "profile": profile,
            "form": form,
            "equipment": equipment,
            "ready": profile is not None
            and publishable_profiles_for(request.user, kind).filter(pk=profile.pk).exists(),
        },
    )


@require_POST
@private_response
@login_required
@transaction.atomic
def profile_submit(request: HttpRequest, organization_id: UUID, kind: str) -> HttpResponse:
    organization = _organization(request, organization_id, kind)
    profile = _profile(request, organization.pk, kind) if organization is not None else None
    if profile is None:
        return render(request, "404.html", status=404)
    _send_for_review(request, profile)
    return redirect("marketplace:profile-edit", organization_id=organization_id, kind=kind)


def _workshop(request: HttpRequest, organization_id: UUID) -> ProviderProfile | None:
    kind = ProviderProfile.Kind.WORKSHOP
    organization = _organization(request, organization_id, kind)
    return _profile(request, organization.pk, kind) if organization is not None else None


def _equipment(request: HttpRequest, profile: ProviderProfile, pk: UUID) -> Equipment | None:
    entries = profile.equipment.filter(pk=pk)
    if request.method == "POST":
        entries = entries.select_for_update(no_key=True)
    return entries.first()


@require_http_methods(["GET", "HEAD", "POST"])
@private_response
@login_required
@transaction.atomic
def equipment_edit(
    request: HttpRequest, organization_id: UUID, pk: UUID | None = None
) -> HttpResponse:
    profile = _workshop(request, organization_id)
    if profile is None:
        return render(request, "404.html", status=404)
    entry = _equipment(request, profile, pk) if pk is not None else None
    if pk is not None and entry is None:
        return render(request, "404.html", status=404)

    form = EquipmentForm(request.POST if request.method == "POST" else None, instance=entry)
    if form.is_valid():
        if entry is None or form.has_changed():
            saved = form.save(commit=False)
            saved.profile = profile
            saved.revise(ReviewStatus.DRAFT)
            saved.save()
        messages.success(request, "Оборудование сохранено.")
        return redirect(
            "marketplace:profile-edit", organization_id=organization_id, kind=profile.kind
        )

    return render(
        request,
        "marketplace/equipment_edit.html",
        {
            "profile": profile,
            "entry": entry,
            "form": form,
        },
    )


@require_POST
@private_response
@login_required
@transaction.atomic
def equipment_submit(request: HttpRequest, organization_id: UUID, pk: UUID) -> HttpResponse:
    profile = _workshop(request, organization_id)
    entry = _equipment(request, profile, pk) if profile is not None else None
    if entry is None:
        return render(request, "404.html", status=404)
    _send_for_review(request, entry)
    return redirect("marketplace:profile-edit", organization_id=organization_id, kind="workshop")


@require_safe
def public_list(request: HttpRequest, kind: str) -> HttpResponse:
    return render(
        request,
        "marketplace/public_list.html",
        {
            "heading": "Мастерские" if kind == ProviderProfile.Kind.WORKSHOP else "Продавцы",
            "profiles": approved_profiles().filter(kind=kind).select_related("organization"),
            "detail_route": f"marketplace:{kind}-detail",
        },
    )


@require_safe
def public_detail(request: HttpRequest, kind: str, pk: UUID) -> HttpResponse:
    profile = get_object_or_404(
        approved_profiles().select_related("organization"), kind=kind, pk=pk
    )
    equipment = (
        profile.equipment.filter(status__in=(ReviewStatus.PENDING, ReviewStatus.VERIFIED))
        if kind == ProviderProfile.Kind.WORKSHOP
        else Equipment.objects.none()
    )
    return render(
        request,
        "marketplace/public_detail.html",
        {
            "profile": profile,
            "back_url": reverse(f"marketplace:{kind}-list"),
            "equipment": equipment,
        },
    )
