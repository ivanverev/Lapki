import re

from django import forms

from pets.models import Pet

from .accounts import PETS_CHANGED
from .models import Subscription, TelegramAccount

ACCOUNT_CHANGED = "Подключение Telegram изменилось. Проверьте текущие настройки."
INVALID_ACTION = "Неизвестное действие. Обновите страницу и попробуйте снова."
INVALID_FIELDS = "Параметры формы неверны или повторяются. Проверьте настройки."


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


def check_parameters(form, allowed, *, multiple=()):
    # QueryDict normally returns only the last value of a scalar field.
    data = form.data
    if form.files or set(data) - {"csrfmiddlewaretoken", "action"} - set(allowed):
        raise forms.ValidationError(INVALID_FIELDS)
    if hasattr(data, "lists") and any(
        len(values) != 1 for key, values in data.lists() if key not in multiple
    ):
        raise forms.ValidationError(INVALID_FIELDS)


class SettingsActionForm(forms.Form):
    payloads = {
        "connect": (),
        "cancel": (),
        "confirm": ("code", "pet"),
        "save": ("pet",),
        "pause": (),
        "resume": (),
        "test": (),
        "disconnect": (),
        "repeat": tuple(RepeatForm.base_fields),
        "digests": (*DigestForm.base_fields, "view_zone", "digest_version"),
    }
    action = forms.ChoiceField(
        choices=[(name, name) for name in payloads],
        error_messages={"required": INVALID_ACTION, "invalid_choice": INVALID_ACTION},
    )
    account_id = forms.CharField(required=False, strip=False)

    def __init__(self, *args, account, **kwargs):
        super().__init__(*args, **kwargs)
        self.account = account

    def clean(self):
        data = super().clean()
        action = data.get("action")
        if not action:
            return data
        allowed = self.payloads[action]
        if action in ("connect", "cancel", "confirm"):
            if self.account or "account_id" in self.data:
                raise forms.ValidationError(ACCOUNT_CHANGED)
        else:
            if not self.account or data.get("account_id") != str(self.account.pk):
                raise forms.ValidationError(ACCOUNT_CHANGED)
            allowed = (*allowed, "account_id")
        check_parameters(self, allowed, multiple=("pet",))
        if action == "repeat" and "auto_repeat" in self.data and self.data["auto_repeat"] != "on":
            raise forms.ValidationError(INVALID_FIELDS)
        if action == "digests" and not DigestForm.base_fields.keys() <= self.data.keys():
            # A blank time disables a digest. A missing input is an incomplete form.
            raise forms.ValidationError(INVALID_FIELDS)
        return data


class PetSelectionField(forms.ModelMultipleChoiceField):
    def clean(self, value):
        # Reject out-of-range keys before Django builds the SQL IN clause.
        for pk in value or ():
            if not re.fullmatch(r"[1-9][0-9]{0,18}", str(pk)) or int(pk) >= 2**63:
                raise forms.ValidationError(PETS_CHANGED)
        if value and len(value) != len(set(value)):
            raise forms.ValidationError("Один питомец выбран несколько раз. Проверьте выбор.")
        return super().clean(value)


class SubscriptionForm(forms.Form):
    pet = PetSelectionField(
        queryset=Pet.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        error_messages={"invalid_choice": PETS_CHANGED, "invalid_pk_value": PETS_CHANGED},
    )

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["pet"].queryset = Pet.objects.visible(user)

    def clean_pet(self):
        return [pet.pk for pet in self.cleaned_data["pet"]]


class ConfirmForm(SubscriptionForm):
    code = forms.RegexField(
        regex=r"\A[0-9]{6}\Z",
        error_messages={
            "required": "Введите шесть цифр из сообщения от бота.",
            "invalid": "Код не подошёл. Введите шесть цифр из сообщения от бота.",
        },
        widget=forms.PasswordInput(
            attrs={
                "type": "text",
                "id": "pair-code",
                "inputmode": "numeric",
                "pattern": "[0-9]{6}",
                "maxlength": 6,
                "autocomplete": "one-time-code",
                "placeholder": "000000",
            }
        ),
    )


class MemberField(forms.ModelChoiceField):
    default_error_messages = {
        "invalid_choice": "Участник недоступен. Проверьте подписку, доступ и состояние чата."
    }

    def label_from_instance(self, obj):
        return obj.account.user.get_username()


class FamilyForm(forms.Form):
    responsible = MemberField(label="Ответственный", queryset=Subscription.objects.none())
    backup = MemberField(label="Резервный получатель", queryset=Subscription.objects.none())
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
        responsible, backup = data.get("responsible"), data.get("backup")
        if responsible and backup and responsible.account.user_id == backup.account.user_id:
            self.add_error("backup", "Выберите другого участника семьи.")
        return data


class FamilyActionForm(forms.Form):
    # The role editor submits only the three fields of FamilyForm.
    action = forms.ChoiceField(
        choices=[("disable", "Отключить")],
        required=False,
        error_messages={"invalid_choice": INVALID_ACTION},
    )

    def clean(self):
        data = super().clean()
        if "action" in self.data and data.get("action") == "":
            raise forms.ValidationError(INVALID_ACTION)
        check_parameters(
            self,
            ("rule_version",) if data.get("action") else ("rule_version", *FamilyForm.base_fields),
        )
        return data
