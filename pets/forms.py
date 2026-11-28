from django import forms
from django.contrib.auth import get_user_model
from django.utils import timezone

from .models import Observation, Pet


def datetime_input():
    return forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"})


class PetForm(forms.ModelForm):
    class Meta:
        model = Pet
        fields = ["name", "species", "breed"]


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
