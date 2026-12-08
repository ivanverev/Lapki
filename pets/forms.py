from io import BytesIO
from uuid import uuid4

from django import forms
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.utils import timezone
from PIL import Image, ImageOps

from .models import Observation, Pet


def datetime_input():
    return forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"})


class PetForm(forms.ModelForm):
    class Meta:
        model = Pet
        fields = ["name", "species", "breed"]


class NewPetForm(PetForm):
    class Meta(PetForm.Meta):
        fields = [*PetForm.Meta.fields, "photo"]
        widgets = {"photo": forms.FileInput(attrs={"accept": "image/jpeg,image/png,image/webp"})}
        help_texts = {"photo": "По желанию. JPG, PNG или WebP, до 10 МБ."}

    def clean_photo(self):
        photo = self.cleaned_data["photo"]
        if not photo:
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


class ObservationForm(forms.ModelForm):
    class Meta:
        model = Observation
        fields = ["observed_at", "weight_kg", "appetite", "activity", "note"]
        widgets = {"observed_at": datetime_input(), "note": forms.Textarea(attrs={"rows": 3})}

    def clean_observed_at(self):
        value = self.cleaned_data["observed_at"]
        if value > timezone.now():
            raise forms.ValidationError("Укажите текущее или прошедшее время.")
        return value

    def clean(self):
        data = super().clean()
        if not any(data.get(key) for key in ("weight_kg", "appetite", "activity", "note")):
            raise forms.ValidationError(
                "Заполните хотя бы один показатель или добавьте комментарий."
            )
        return data
