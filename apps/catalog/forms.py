from django import forms

from .models import AttributeDefinition, Category, MachineModel, Manufacturer


class MachineFilterForm(forms.Form):
    machine = forms.ModelChoiceField(
        label="Модель техники",
        queryset=MachineModel.objects.select_related("manufacturer"),
        required=False,
        empty_label="Все модели",
    )


class ParameterChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj: AttributeDefinition) -> str:
        unit = obj.get_unit_display()
        return f"{obj} — {unit}" if unit else str(obj)


class CatalogFilterForm(MachineFilterForm):
    q = forms.CharField(
        label="Название или артикул", max_length=150, required=False, widget=forms.SearchInput()
    )
    category = forms.ModelChoiceField(
        label="Категория",
        queryset=Category.objects.all(),
        required=False,
        empty_label="Все категории",
    )
    manufacturer = forms.ModelChoiceField(
        label="Производитель детали",
        queryset=Manufacturer.objects.all(),
        required=False,
        empty_label="Все производители",
    )
    machine_type = forms.ChoiceField(label="Тип техники", required=False)
    parameter = ParameterChoiceField(
        label="Характеристика",
        queryset=AttributeDefinition.objects.select_related("category").filter(
            data_type=AttributeDefinition.DataType.NUMBER
        ),
        required=False,
        empty_label="Без фильтра",
    )
    min_value = forms.DecimalField(
        label="Значение от", required=False, max_digits=30, decimal_places=9, localize=True
    )
    max_value = forms.DecimalField(
        label="Значение до", required=False, max_digits=30, decimal_places=9, localize=True
    )
    field_order = (
        "q",
        "category",
        "manufacturer",
        "machine_type",
        "machine",
        "parameter",
        "min_value",
        "max_value",
    )

    def __init__(self, *args, fixed_machine: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        if fixed_machine:
            self.fields.pop("machine")
            self.fields.pop("machine_type")
            return

        types = (
            MachineModel.objects.exclude(machine_type="")
            .order_by("machine_type")
            .values_list("machine_type", flat=True)
            .distinct()
        )
        self.fields["machine_type"] = forms.ChoiceField(
            label="Тип техники",
            choices=[("", "Все типы"), *((name, name) for name in types)],
            required=False,
        )

    def clean(self):
        data = super().clean() or self.cleaned_data
        machine = data.get("machine")
        machine_type = data.get("machine_type")
        if machine and machine_type and machine.machine_type != machine_type:
            self.add_error("machine", "Выбранная модель не относится к указанному типу техники.")
        minimum, maximum = data.get("min_value"), data.get("max_value")
        if (minimum is not None or maximum is not None) and not data.get("parameter"):
            self.add_error("parameter", "Выберите характеристику и её единицу измерения.")
        if minimum is not None and maximum is not None and minimum > maximum:
            self.add_error("max_value", "Верхняя граница меньше нижней.")
        return data
