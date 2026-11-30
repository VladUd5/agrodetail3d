from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from apps.accounts.models import User
from apps.files.views import asset_download_url

from .forms import RequestForm
from .services import ready_assets_for, requests_for, save_draft


@never_cache
@login_required
@require_safe
def request_list(request: HttpRequest) -> HttpResponse:
    assert isinstance(request.user, User)
    page = Paginator(requests_for(request.user), 25).get_page(request.GET.get("page"))
    return render(request, "requests/list.html", {"page_obj": page})


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def request_create(request: HttpRequest) -> HttpResponse:
    assert isinstance(request.user, User)
    form = RequestForm(request.POST if request.method == "POST" else None, customer=request.user)
    if form.is_valid():
        try:
            draft = save_draft(
                request.user,
                form.save(commit=False),
                {asset.pk for asset in form.cleaned_data["attachments"]},
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            return redirect("requests:detail", request_id=draft.pk)
    return render(request, "requests/form.html", {"form": form})


@never_cache
@login_required
@require_safe
def request_detail(request: HttpRequest, request_id: UUID) -> HttpResponse:
    assert isinstance(request.user, User)
    record = get_object_or_404(requests_for(request.user), pk=request_id)
    assets = ready_assets_for(request.user).filter(requestattachment__request=record)
    attachments = [(asset, asset_download_url(asset)) for asset in assets]
    return render(request, "requests/detail.html", {"record": record, "attachments": attachments})
