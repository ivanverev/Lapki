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
