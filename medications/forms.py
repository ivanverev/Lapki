from django import forms
from django.core.exceptions import ValidationError
from PIL import Image

from .models import SPECIES, CatalogProposal, Medication, species_choices
from .photos import thumbnail, validate_source


class ProposalForm(forms.ModelForm):
    url = forms.URLField(
        label="Ссылка на препарат",
        required=False,
        max_length=1000,
        assume_scheme="https",
        validators=[validate_source],
    )
    picture = forms.FileField(
        label="Фото упаковки",
        required=False,
        help_text="JPG, PNG или WebP до 5 МБ. Используйте своё фото без личных данных.",
        widget=forms.FileInput(attrs={"accept": "image/jpeg,image/png,image/webp"}),
    )

    class Meta:
        model = CatalogProposal
        fields = ("name", "producer", "form", "strength", "package", "url")

    def clean_picture(self):
        picture = self.cleaned_data["picture"]
        if not picture:
            return None
        if picture.size > 5_000_000:
            raise ValidationError("Файл больше 5 МБ.")
        try:
            return thumbnail(picture)
        except (ValueError, OSError, Image.DecompressionBombError, SyntaxError) as exc:
            raise ValidationError(
                "Выберите статичное изображение JPG, PNG или WebP до 40 Мп."
            ) from exc


class FilterSelect(forms.Select):
    """Keep an active filter visible but out of the menu when a search has no matches."""

    unavailable = None

    def create_option(self, *args, **kwargs):
        option = super().create_option(*args, **kwargs)
        if option["value"] == self.unavailable:
            option["attrs"]["hidden"] = True
        return option


class Filters(forms.Form):
    DISPENSING = {
        "yes": (True, "По рецепту"),
        "no": (False, "Без рецепта"),
        "unknown": (None, "Не указан"),
    }

    q = forms.CharField(
        label="Название или действующее вещество",
        required=False,
        max_length=160,
        widget=forms.TextInput(
            attrs={"type": "search", "placeholder": "Название или действующее вещество"}
        ),
    )
    species = forms.ChoiceField(label="Вид животного", required=False, widget=FilterSelect)
    form = forms.ChoiceField(label="Форма выпуска", required=False, widget=FilterSelect)
    group = forms.ChoiceField(label="Фармакологическая группа", required=False, widget=FilterSelect)
    prescription = forms.ChoiceField(label="Отпуск", required=False, widget=FilterSelect)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("species", "form", "group", "prescription"):
            field = self.fields[name]
            choices = self._choices(name, self._matching(self.data, exclude=name))
            selected = self.data.get(name)
            if selected and selected not in choices:
                # A new search or a bookmarked URL can give an empty intersection.
                catalog = self._choices(name, Medication.objects.all())
                if selected in catalog:
                    choices[selected] = catalog[selected]
                    field.widget.unavailable = selected
            field.choices = choices

    def _choices(self, name, items):
        if name == "species":
            names = species_choices(items)
            present = {value.casefold() for value in names}
            choices = {"": "Все виды"}
            for key, label in (("cat", "Кошки"), ("dog", "Собаки")):
                if not present.isdisjoint(SPECIES[key]):
                    choices[key] = label
            aliases = {v for variants in SPECIES.values() for v in variants}
            choices.update((v, v) for v in names if v and v.casefold() not in aliases)
            return choices
        if name == "prescription":
            present = set(items.order_by().values_list(name, flat=True).distinct())
            choices = {"": "Любой"}
            for key, (value, label) in self.DISPENSING.items():
                if value in present:
                    choices[key] = label
            return choices
        values = items.order_by(name).values_list(name, flat=True).distinct()
        return {"": "Все", **{v: v for v in values if v}}

    def _matching(self, data, exclude=None):
        query = data.get("q", "").strip()
        if len(query) > self.fields["q"].max_length:
            return Medication.objects.none()
        items = Medication.objects.search(query)
        if exclude != "species":
            items = items.for_species(data.get("species"))
        for field in ("form", "group"):
            if field != exclude and data.get(field):
                items = items.filter(**{field: data[field]})
        if exclude != "prescription" and data.get("prescription"):
            if data["prescription"] not in self.DISPENSING:
                return items.none()
            value, _ = self.DISPENSING[data["prescription"]]
            items = items.filter(prescription=value)
        return items

    def results(self):
        if not self.is_valid():
            return Medication.objects.none()
        return self._matching(self.cleaned_data)
