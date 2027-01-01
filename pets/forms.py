from io import BytesIO
from uuid import uuid4

from django import forms
from django.contrib.auth.forms import UsernameField
from django.core import signing
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import UploadedFile
from django.utils import formats, timezone
from PIL import Image, ImageOps

from .identity import resolve
from .models import Observation, Pet
from .zones import LEGACY_ZONE, birthday_today, zone_name


class LocalDateTimeField(forms.DateTimeField):
    original = None

    def to_python(self, value):
        if (
            self.original
            and value == timezone.localtime(self.original).isoformat(timespec="minutes")[:16]
        ):
            return self.original
        try:
            return super().to_python(value)
        except forms.ValidationError as error:
            if error.code != "ambiguous_timezone":
                raise
            city = zone_name(timezone.get_current_timezone())
            raise forms.ValidationError(
                f"Из-за перевода часов это время пропущено или повторяется ({city}). "
                "Для точного ввода выберите всемирное время (UTC).",
                code=error.code,
            ) from error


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

    def save_once(self, *, defaults=None, **scope):
        """Вернуть запись и признак того, что её сохранил именно этот запрос."""
        if self.instance.pk:
            return self.save(), True
        return type(self.instance).objects.get_or_create(
            **scope,
            submission_id=self.cleaned_data["submission_id"],
            defaults=self.cleaned_data if defaults is None else defaults,
        )


def revision_signer(instance, purpose="edit"):
    if isinstance(instance, Observation):
        return signing.Signer(
            salt=f"pets.observation.{purpose}.{instance.pk}.{instance.pet_id}.{instance.author_id}"
        )
    return signing.Signer(salt=f"pets.{purpose}.{instance.pk}.{instance.owner_id}")


class RevisionAdminForm(forms.ModelForm):
    edit_version = forms.CharField(required=False, widget=forms.HiddenInput, strip=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial["edit_version"] = revision_signer(self.instance).sign(
                self.instance.revision
            )

    def clean(self):
        data = super().clean()
        if self.instance.pk and data.get("edit_version") != self.initial["edit_version"]:
            raise forms.ValidationError(self.version_error)
        return data


class PetValidationMixin:
    def clean_custom_species(self):
        if self.cleaned_data.get("species") != "other":
            return ""
        value = self.cleaned_data["custom_species"]
        if not value:
            raise forms.ValidationError("Укажите вид животного, например «Кролик».")
        return value

    def clean_birth_date(self):
        value = self.cleaned_data["birth_date"]
        self.instance.validate_birth_date_change(value)
        return value


class PetAdminForm(PetValidationMixin, RevisionAdminForm):
    version_error = (
        "Карточка изменилась или версия не указана. Откройте её заново и проверьте правки."
    )


class RevisionForm(SaveOnceForm):
    # Transfer dependent fields as a single choice when resolving a conflict.
    linked_fields = {}
    revision = forms.CharField(
        widget=forms.HiddenInput,
        strip=False,
        error_messages={"required": "Версия отсутствует. Откройте форму заново."},
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial["revision"] = revision_signer(self.instance).sign(self.instance.revision)
        else:
            del self.fields["revision"]

    def clean_revision(self):
        if (
            hasattr(self.data, "getlist")
            and len(self.data.getlist(self.add_prefix("revision"))) != 1
        ):
            raise forms.ValidationError("Получено несколько версий. Откройте форму заново.")
        try:
            value = revision_signer(self.instance).unsign(self.cleaned_data["revision"])
            return int(value)
        except (signing.BadSignature, ValueError) as error:
            raise forms.ValidationError("Версия недействительна. Откройте форму заново.") from error

    def review_changes(self, current):
        token = revision_signer(current, "review").sign(current.revision)
        if self.data.get("review") == token:
            selected = self.data.getlist("transfer")
            initial = {
                key: self.cleaned_data[key]
                for key in self.Meta.fields
                if key != "photo" and self.linked_fields.get(key, key) in selected
            }
            return {"form": type(self)(instance=current, initial=initial), "reviewed": True}

        if "photo" in self.fields:
            self.fields["photo"].disabled = True
            self.fields["photo"].help_text = "Заменить фото можно после проверки правок."
        return {
            "form": self,
            "review": token,
            "current": current,
            "differences": list(self.differences(current)),
        }

    def differences(self, current):
        changed = {
            self.linked_fields.get(key, key)
            for key in self.Meta.fields
            if key != "photo" and getattr(current, key) != self.cleaned_data[key]
        }
        for key in self.Meta.fields:
            if key not in changed:
                continue
            before, after = getattr(current, key), self.cleaned_data[key]
            field = self.fields[key]
            if key in self.linked_fields.values():
                display = f"get_{key}_display"
                before, after = getattr(current, display)(), getattr(self.instance, display)()
            elif isinstance(field, forms.ChoiceField):
                choices = dict(field.choices)
                before, after = choices.get(before), choices.get(after)
            elif isinstance(field, forms.DateTimeField):
                before = timezone.localtime(before).strftime("%d.%m.%Y %H:%M:%S")
                after = timezone.localtime(after).strftime("%d.%m.%Y %H:%M:%S")
            elif isinstance(field, forms.DecimalField):
                before, after = formats.localize(before), formats.localize(after)
            elif isinstance(field, forms.DateField):
                before = before.strftime("%d.%m.%Y") if before else ""
                after = after.strftime("%d.%m.%Y") if after else ""
            yield {"key": key, "label": field.label, "current": before, "entered": after}


class PetForm(PetValidationMixin, RevisionForm):
    linked_fields = {"custom_species": "species"}

    class Meta:
        model = Pet
        fields = [
            "name",
            "species",
            "custom_species",
            "breed",
            "photo",
            "birth_date",
            "sex",
            "neuter_status",
            "chronic_conditions",
            "allergies",
        ]
        widgets = {
            "custom_species": forms.TextInput(attrs={"placeholder": "Например, кролик"}),
            "photo": forms.FileInput(attrs={"accept": "image/jpeg,image/png,image/webp"}),
            "birth_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "chronic_conditions": forms.Textarea(attrs={"rows": 2}),
            "allergies": forms.Textarea(attrs={"rows": 2}),
        }
        help_texts = {"photo": "По желанию. JPG, PNG или WebP, до 10 МБ."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["birth_date"].widget.attrs.update(
            {"min": "0002-01-01", "max": birthday_today().isoformat(), "data-zone": LEGACY_ZONE}
        )
        self.fields[
            "birth_date"
        ].help_text = "Дату рождения сверяем с приёмами и наблюдениями по времени Екатеринбурга."
        self.fields["species"].choices = Pet.SPECIES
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
    username = UsernameField(label="Логин участника", max_length=150)

    def __init__(self, *args, pet, **kwargs):
        super().__init__(*args, **kwargs)
        self.pet = pet

    def clean_username(self):
        user = resolve(self.cleaned_data["username"])
        if not user or not user.is_active:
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
        pet = data.get("pet") if "pet" in self.fields else getattr(self.instance, "pet", None)
        if pet and data.get("observed_at"):
            try:
                pet.validate_observation_time(data["observed_at"])
            except forms.ValidationError as error:
                self.add_error("observed_at", error)
        if (
            not self.errors
            and data.get("weight_kg") is None
            and not any(data.get(key) for key in ("appetite", "activity", "note"))
        ):
            raise forms.ValidationError(
                "Заполните хотя бы один показатель или добавьте комментарий."
            )
        return data


class ObservationForm(ObservationValidationMixin, RevisionForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            field = self.fields["observed_at"]
            field.original = self.instance.observed_at
            field.help_text = (
                f"Исходное время: {timezone.localtime(field.original):%d.%m.%Y %H:%M:%S UTC%z}"
            )
        for key in ("appetite", "activity"):
            field = self.fields[key]
            field.choices = [("", "Не указано"), *list(field.choices)[1:]]

    def clean_observed_at(self):
        value = super().clean_observed_at()
        # The diary input shows minutes. Preserve finer timestamps from the admin.
        original = self.instance.observed_at
        if self.instance.pk and original.replace(second=0, microsecond=0) == value:
            return original
        return value

    class Meta:
        model = Observation
        fields = ["observed_at", "weight_kg", "appetite", "activity", "note"]
        localized_fields = ["weight_kg"]
        field_classes = {"observed_at": LocalDateTimeField}
        widgets = {
            "observed_at": datetime_input(),
            "weight_kg": forms.TextInput(attrs={"inputmode": "decimal"}),
            "note": forms.Textarea(attrs={"rows": 3}),
        }


class ObservationAdminForm(ObservationValidationMixin, RevisionAdminForm):
    view_zone = forms.CharField(
        widget=forms.HiddenInput, initial=timezone.get_current_timezone_name
    )

    def clean_view_zone(self):
        if self.cleaned_data["view_zone"] != timezone.get_current_timezone_name():
            raise forms.ValidationError("Часовой пояс изменился. Откройте форму заново.")
        return self.cleaned_data["view_zone"]

    def clean_pet(self):
        # The admin POST transaction must also lock a newly selected pet.
        return Pet.objects.select_for_update().get(pk=self.cleaned_data["pet"].pk)

    version_error = (
        "Наблюдение изменилось или версия не указана. Откройте его заново и проверьте правки."
    )

    class Meta:
        model = Observation
        fields = "__all__"
        localized_fields = ["weight_kg"]
