from django import forms

from .models import SPECIES, Medication, species_choices


class Filters(forms.Form):
    q = forms.CharField(
        label="Название или действующее вещество",
        required=False,
        max_length=160,
        widget=forms.TextInput(
            attrs={"type": "search", "placeholder": "Название или действующее вещество"}
        ),
    )
    species = forms.ChoiceField(label="Вид животного", required=False)
    form = forms.ChoiceField(label="Форма выпуска", required=False)
    group = forms.ChoiceField(label="Фармакологическая группа", required=False)
    prescription = forms.ChoiceField(
        label="Отпуск",
        required=False,
        choices=[
            ("", "Любой"),
            ("yes", "По рецепту"),
            ("no", "Без рецепта"),
            ("unknown", "Не указан"),
        ],
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        aliases = {v for names in SPECIES.values() for v in names}
        self.fields["species"].choices = [
            ("", "Все виды"),
            ("cat", "Кошки"),
            ("dog", "Собаки"),
            *((v, v) for v in species_choices() if v.casefold() not in aliases),
        ]
        for field in ("form", "group"):
            values = Medication.objects.order_by(field).values_list(field, flat=True).distinct()
            self.fields[field].choices = [("", "Все"), *((v, v) for v in values if v)]

    def results(self):
        if not self.is_valid():
            return Medication.objects.none()
        data = self.cleaned_data
        items = Medication.objects.search(data["q"]).for_species(data["species"])
        for field in ("form", "group"):
            if data[field]:
                items = items.filter(**{field: data[field]})
        if data["prescription"]:
            items = items.filter(
                prescription={"yes": True, "no": False, "unknown": None}[data["prescription"]]
            )
        return items
