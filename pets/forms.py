from io import BytesIO
from uuid import uuid4

from django import forms
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import UploadedFile
from django.utils import timezone
from PIL import Image, ImageOps

from .models import Observation, Pet


def datetime_input():
    return forms.DateTimeInput(
        format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local", "min": "0002-01-01T00:00"}
    )


def validate_recorded_time(value):
    # The first local hours of year 1 cannot be represented in UTC.
    if value.year < 2:
        raise forms.ValidationError("Выберите дату не раньше 01.01.0002.")


class SaveOnceForm(forms.ModelForm):
    submission_id = forms.UUIDField(
        initial=uuid4,
        widget=forms.HiddenInput,
        error_messages={
            "required": "Обновите страницу и отправьте форму ещё раз.",
            "invalid": "Обновите страницу и отправьте форму ещё раз.",
        },
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            del self.fields["submission_id"]

    def save_once(self, **scope):
        """Вернуть запись и признак того, что её сохранил именно этот запрос."""
        if self.instance.pk:
            return self.save(), True
        return type(self.instance).objects.get_or_create(
            **scope, submission_id=self.cleaned_data["submission_id"], defaults=self.cleaned_data
        )


class PetForm(SaveOnceForm):
    class Meta:
        model = Pet
        fields = [
            "name",
            "species",
            "breed",
            "photo",
            "birth_date",
            "sex",
            "neuter_status",
            "chronic_conditions",
            "allergies",
        ]
        widgets = {
            "photo": forms.FileInput(attrs={"accept": "image/jpeg,image/png,image/webp"}),
            "birth_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "chronic_conditions": forms.Textarea(attrs={"rows": 2}),
            "allergies": forms.Textarea(attrs={"rows": 2}),
        }
        help_texts = {"photo": "По желанию. JPG, PNG или WebP, до 10 МБ."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["birth_date"].widget.attrs["max"] = timezone.localdate().isoformat()
        species = self.fields["species"]
        species.choices = [("", "Выберите вид"), *list(species.choices)[1:]]
        for key in ("sex", "neuter_status"):
            field = self.fields[key]
            field.choices = [("", "Не указано"), *list(field.choices)[1:]]

    def clean_photo(self):
        photo = self.cleaned_data["photo"]
        if not isinstance(photo, UploadedFile):
            return None
        if photo.image.format not in {"JPEG", "PNG", "WEBP"}:
            raise forms.ValidationError("Выберите фотографию в формате JPG, PNG или WebP.")
        if photo.size > 10 * 1024 * 1024:
            raise forms.ValidationError("Размер фотографии должен быть не больше 10 МБ.")
        if photo.image.width * photo.image.height > 50_000_000:
            raise forms.ValidationError("Выберите фотографию с разрешением до 50 мегапикселей.")

        try:
            with Image.open(photo) as image, BytesIO() as output:
                ImageOps.exif_transpose(image, in_place=True)
                image.thumbnail((1024, 1024))
                mode = "RGBA" if image.has_transparency_data else "RGB"
                image.convert(mode).save(output, format="WEBP")
                return ContentFile(output.getvalue(), name=f"{uuid4().hex}.webp")
        except (OSError, ValueError) as error:
            raise forms.ValidationError("Не удалось прочитать фотографию.") from error


class ShareForm(forms.Form):
    username = forms.CharField(label="Логин участника", max_length=150)

    def __init__(self, *args, pet, **kwargs):
        super().__init__(*args, **kwargs)
        self.pet = pet

    def clean_username(self):
        user = (
            get_user_model()
            .objects.filter(username=self.cleaned_data["username"], is_active=True)
            .first()
        )
        if not user:
            raise forms.ValidationError(
                "Нет такого пользователя. Проверьте логин или попросите участника зарегистрироваться."
            )
        if user == self.pet.owner or self.pet.access.filter(user=user).exists():
            raise forms.ValidationError("У этого пользователя уже есть доступ.")
        return user


class ObservationValidationMixin:
    def clean_observed_at(self):
        value = self.cleaned_data["observed_at"]
        validate_recorded_time(value)
        if value > timezone.now():
            raise forms.ValidationError("Укажите текущее или прошедшее время.")
        return value

    def clean(self):
        data = super().clean()
        if (
            not self.errors
            and data.get("weight_kg") is None
            and not any(data.get(key) for key in ("appetite", "activity", "note"))
        ):
            raise forms.ValidationError(
                "Заполните хотя бы один показатель или добавьте комментарий."
            )
        return data


class ObservationForm(ObservationValidationMixin, SaveOnceForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for key in ("appetite", "activity"):
            field = self.fields[key]
            field.choices = [("", "Не указано"), *list(field.choices)[1:]]

    class Meta:
        model = Observation
        fields = ["observed_at", "weight_kg", "appetite", "activity", "note"]
        localized_fields = ["weight_kg"]
        widgets = {
            "observed_at": datetime_input(),
            "weight_kg": forms.TextInput(attrs={"inputmode": "decimal"}),
            "note": forms.Textarea(attrs={"rows": 3}),
        }


class ObservationAdminForm(ObservationValidationMixin, forms.ModelForm):
    class Meta:
        model = Observation
        fields = "__all__"
        localized_fields = ["weight_kg"]
