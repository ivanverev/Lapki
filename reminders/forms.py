from django import forms

from .models import Subscription, TelegramAccount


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
            field: forms.TimeInput(format="%H:%M", attrs={"type": "time"}) for field in fields
        }

    def clean(self):
        data = super().clean()
        for key, when in list(data.items()):
            if when and (when.second or when.microsecond):
                self.add_error(key, "Укажите время в часах и минутах.")
        return data


class MemberField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return obj.account.user.get_username()


class FamilyForm(forms.Form):
    responsible = MemberField(label="Ответственный", queryset=Subscription.objects.none())
    backup = MemberField(label="Кого предупредить", queryset=Subscription.objects.none())
    delay_minutes = forms.IntegerField(
        label="Задержка, мин", min_value=1, max_value=719, initial=30
    )

    def __init__(self, *args, members, **kwargs):
        super().__init__(*args, **kwargs)
        for key in ("responsible", "backup"):
            self.fields[key].queryset = members
            self.fields[key].empty_label = "Выберите участника"

    def clean(self):
        data = super().clean()
        if data.get("backup") and data["backup"] == data.get("responsible"):
            self.add_error("backup", "Выберите другого участника семьи.")
        return data
