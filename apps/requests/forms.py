from typing import cast

from django import forms
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.permissions import fleet_machines_for
from apps.catalog.selectors import published_parts
from apps.files.models import FileAsset

from .models import Request
from .services import MAX_ATTACHMENTS, ready_assets_for


class AttachmentChoices(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj: FileAsset) -> str:
        date = timezone.localtime(obj.created_at).strftime("%d.%m.%Y %H:%M:%S")
        return f"{obj.get_purpose_display()} · {date} · {obj.size} байт"


class RequestForm(forms.ModelForm):
    attachments = AttachmentChoices(
        queryset=FileAsset.objects.none(),
        required=False,
        label="Вложения",
        help_text=f"Выберите до {MAX_ATTACHMENTS} файлов. Для готового чертежа нужен PDF.",
    )

    class Meta:
        model = Request
        fields = ["branch", "machine", "part", "description", "quantity", "deadline", "region"]
        widgets = {"deadline": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})}
        help_texts = {
            "part": "Укажите только для известной детали.",
            "description": "Укажите, что нужно восстановить или изготовить, и что известно о детали.",
        }

    def __init__(self, *args, customer: User, **kwargs):
        super().__init__(*args, **kwargs)
        cast(forms.ModelChoiceField, self.fields["machine"]).queryset = fleet_machines_for(customer)
        cast(
            forms.ModelChoiceField, self.fields["part"]
        ).queryset = published_parts().select_related("manufacturer")
        cast(AttachmentChoices, self.fields["attachments"]).queryset = ready_assets_for(customer)

    def clean(self):
        data = super().clean() or {}
        # Validate the branch before ModelForm also checks database constraints.
        if data.get("branch") == Request.Branch.KNOWN:
            if "part" in data and data["part"] is None:
                self.add_error("part", "Выберите известную деталь из каталога.")
        elif data.get("branch") and data.get("part") is not None:
            self.add_error(
                "part", "Деталь из каталога указывается только в сценарии известной детали."
            )
        return data
