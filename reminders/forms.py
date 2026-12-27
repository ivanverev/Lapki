from django import forms

from .models import TelegramAccount


class RepeatForm(forms.ModelForm):
    class Meta:
        model = TelegramAccount
        fields = ["repeat_minutes", "auto_repeat"]
        widgets = {"repeat_minutes": forms.NumberInput(attrs={"min": 1, "max": 719})}


class DigestForm(forms.ModelForm):
    class Meta:
        model = TelegramAccount
        fields = ["morning_time", "evening_time", "weekly_time", "ending_time"]
        widgets = {
            field: forms.TimeInput(format="%H:%M", attrs={"type": "time"})
            for field in fields
        }

    def clean(self):
        data = super().clean()
        for key, when in list(data.items()):
            if when and (when.second or when.microsecond):
                self.add_error(key, "Укажите время в часах и минутах.")
        return data
