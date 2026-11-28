from django import forms
from django.contrib.auth.forms import AuthenticationForm

from apps.catalog.models import MachineModel

from .models import MachineInstance


class AccountEmailForm(forms.Form):
    email = forms.EmailField(
        label="Email",
        max_length=254,
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )


class EmailAuthenticationForm(AuthenticationForm):
    username = forms.EmailField(
        label="Email",
        max_length=254,
        widget=forms.EmailInput(attrs={"autocomplete": "username"}),
    )


class MachineInstanceForm(forms.ModelForm):
    machine_model = forms.ModelChoiceField(
        label="Модель техники",
        queryset=MachineModel.objects.select_related("manufacturer"),
    )

    class Meta:
        model = MachineInstance
        fields = ("machine_model", "name", "serial")
        help_texts = {
            "name": "Необязательно. Поможет отличать одинаковые модели.",
            "serial": "Необязательно. Видите только вы.",
        }
