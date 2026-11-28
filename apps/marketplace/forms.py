from django import forms

from .models import Equipment, ProviderProfile


class ProfileForm(forms.ModelForm):
    class Meta:
        model = ProviderProfile
        fields = ("display_name", "location", "contacts", "description")
        widgets = {"description": forms.Textarea(attrs={"rows": 4})}


class EquipmentForm(forms.ModelForm):
    class Meta:
        model = Equipment
        fields = (
            "name",
            "technology",
            "material",
            "max_x_mm",
            "max_y_mm",
            "max_z_mm",
            "tolerance_mm",
            "proof_reference",
        )
        help_texts = {
            "proof_reference": "Только для модератора. Не добавляйте ссылки с токенами или персональные данные.",
        }
