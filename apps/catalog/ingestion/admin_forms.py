from django import forms

from apps.accounts.models import User
from apps.catalog.models import Category, IngestionSource, Manufacturer

from .review import CREATE_DRAFT, LINK_EXISTING, REJECT, can_review


class IngestionSourceForm(forms.ModelForm):
    approve_now = forms.BooleanField(
        label="Одобрить и включить сохранённую конфигурацию",
        required=False,
        help_text="После создания или изменения настроек сначала сохраните источник выключенным.",
    )

    class Meta:
        model = IngestionSource
        fields = "__all__"

    def clean(self):
        data = super().clean()
        assert data is not None
        if data.get("enabled") and self.instance._state.adding:
            self.add_error("enabled", "Новый источник сначала сохраняется выключенным.")
        if data.get("approve_now"):
            if not data.get("metadata_allowed") or not data.get("rights_reference"):
                self.add_error("approve_now", "Укажите основание и разрешите сбор метаданных.")
        elif data.get("enabled") and (not self.instance.pk or not self.instance.enabled):
            self.add_error("enabled", "Включение требует явного одобрения.")
        return data


class CandidateReviewForm(forms.Form):
    decision = forms.ChoiceField(label="Решение")
    manufacturer = forms.ModelChoiceField(
        queryset=Manufacturer.objects.all(),
        required=False,
        label="Производитель",
    )
    category = forms.ModelChoiceField(
        queryset=Category.objects.all(),
        required=False,
        label="Категория",
    )
    existing_part_id = forms.UUIDField(required=False, label="UUID существующей детали")
    note = forms.CharField(
        label="Обоснование",
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, actor: User, *args, **kwargs):
        super().__init__(*args, **kwargs)
        choices = [(REJECT, "Отклонить")]
        if can_review(actor, apply=True):
            choices.insert(0, (CREATE_DRAFT, "Создать черновик"))
        else:
            del self.fields["manufacturer"], self.fields["category"]
        if can_review(actor, link=True):
            choices.insert(1, (LINK_EXISTING, "Привязать к существующей детали"))
        else:
            del self.fields["existing_part_id"]
        decision = self.fields["decision"]
        assert isinstance(decision, forms.ChoiceField)
        decision.choices = choices

    def clean(self):
        data = super().clean()
        assert data is not None
        if data.get("decision") in (CREATE_DRAFT, LINK_EXISTING):
            for field in ("manufacturer", "category"):
                if not data.get(field):
                    self.add_error(field, "Выберите значение.")
            if data.get("decision") == LINK_EXISTING and not data.get("existing_part_id"):
                self.add_error("existing_part_id", "Укажите UUID детали для привязки.")
            if data.get("decision") == CREATE_DRAFT and data.get("existing_part_id"):
                self.add_error("existing_part_id", "Оставьте пустым при создании черновика.")
        return data
