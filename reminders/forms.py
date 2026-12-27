from django import forms

from .models import TelegramAccount


class RepeatForm(forms.ModelForm):
    class Meta:
        model = TelegramAccount
        fields = ["repeat_minutes", "auto_repeat"]
        widgets = {"repeat_minutes": forms.NumberInput(attrs={"min": 1, "max": 719})}
