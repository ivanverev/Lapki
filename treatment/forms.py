from collections import defaultdict

from django import forms
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db.models import Count, Max, Min
from django.utils import timezone

from medications.models import Medication
from medications.presentation import RELEASE_SIGNER, release_change, snapshot
from pets.forms import LocalDateTimeField, SaveOnceForm, datetime_input, validate_recorded_time
from pets.models import Pet
from pets.zones import ZoneField

from .models import DAYS, MARK_CHOICES, STATUS_LABELS, Course, IntakeCorrection, Prescription
from .services.calendar import MAX_DATE, MIN_DATE
from .services.schedule import (
    TimeConfirmationRequired,
    actual_time_error,
    course_version,
    planned_events,
    preview_version,
    publication_error,
    slot_pairs,
    summary,
    validate_planned_time,
)


def date_input():
    return forms.DateInput(
        format="%Y-%m-%d",
        attrs={"type": "date", "min": MIN_DATE.isoformat(), "max": MAX_DATE.isoformat()},
    )


def ordered(data):
    a, b = data.get("start_date"), data.get("end_date")
    if a and b and not MIN_DATE <= a <= b <= MAX_DATE:
        raise ValidationError(
            "Проверьте даты. Начало должно быть не позже окончания, допустимы годы 2–9998."
        )
    return a, b


class ScheduleEditForm(SaveOnceForm):
    edit_version = forms.CharField(
        widget=forms.HiddenInput,
        strip=False,
        error_messages={"required": "Версия формы отсутствует. Откройте её заново."},
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            del self.fields["edit_version"]

    def matches(self, current):
        # Validation mutates self.instance. Compare the original snapshot and the
        # submitted token to a separate, locked copy before writing any fields.
        if hasattr(self.data, "getlist") and len(self.data.getlist("edit_version")) != 1:
            return False
        version = self.cleaned_data.get("edit_version")
        return version == self.initial["edit_version"] == self.version(current)

    def save_edit(self):
        self.instance.save(update_fields=self._meta.fields)
        return self.instance


class CourseForm(ScheduleEditForm):
    schedule_zone = ZoneField(
        label="Часовой пояс графика",
        help_text="Все даты и часы назначений этого курса вводятся в выбранном поясе. После сохранения он фиксируется.",
    )

    class Meta:
        model = Course
        fields = ["title", "schedule_zone", "start_date", "end_date"]
        widgets = {"start_date": date_input(), "end_date": date_input()}

    @staticmethod
    def limits(course):
        # These are the constraints on editable dates, including drafts added
        # or moved since the course form was opened.
        return course.prescriptions.aggregate(
            first=Min("start_date"), last=Max("end_date"), published=Count("published_at")
        )

    def version(self, course):
        return course_version(course, self.limits(course))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            if self.is_bound and "schedule_zone" not in self.data:
                self.data = self.data.copy()
                self.data["schedule_zone"] = self.instance.schedule_zone
            return
        self.fields["schedule_zone"].disabled = True
        self.bounds = self.limits(self.instance)
        version = self.initial["edit_version"] = course_version(self.instance, self.bounds)
        # A newly published schedule must not hide the dates entered before
        # publication. A stale form can only be shown for comparison.
        if self.bounds["published"] and (
            not self.is_bound or self.data.get("edit_version") == version
        ):
            for field in ("start_date", "end_date"):
                self.fields[field].disabled = True
            self.fields[
                "end_date"
            ].help_text = "После публикации назначения даты курса зафиксированы."

    def clean(self):
        data = super().clean()
        a, b = ordered(data)
        if (
            self.instance.pk
            and a
            and b
            and self.bounds["first"]
            and (self.bounds["first"] < a or self.bounds["last"] > b)
        ):
            raise ValidationError(
                "В этот период не помещаются все назначения. Сначала измените даты черновиков."
            )
        return data


class PrescriptionForm(ScheduleEditForm):
    @staticmethod
    def version(rx):
        return signing.Signer(salt="treatment.draft.edit").signature(preview_version(rx))

    release_version = forms.CharField(required=False, widget=forms.HiddenInput)
    medication = forms.ModelChoiceField(
        queryset=Medication.objects.all(),
        required=False,
        widget=forms.HiddenInput,
        error_messages={
            "invalid_choice": "Препарат не найден. Повторите поиск или введите название вручную."
        },
    )
    medicine_name = forms.CharField(
        label="Препарат",
        required=False,
        max_length=512,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "off",
                "placeholder": "Введите название или действующее вещество",
            }
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound and "schedule" not in self.data:
            # Forms opened before the new schedule selector used weekly slots.
            self.data = self.data.copy()
            self.data["schedule"] = Prescription.Schedule.WEEKLY
        if self.instance.pk:
            self.initial["edit_version"] = self.version(self.instance)
            if self.instance.release_snapshot:
                self.initial["release_version"] = RELEASE_SIGNER.sign_object(
                    self.instance.release_snapshot
                )
        else:
            self.initial["schedule"] = Prescription.Schedule.DAILY
        self.fields[
            "schedule"
        ].help_text = f"До {settings.MAX_INTAKES_PER_PRESCRIPTION} приёмов на одно назначение."
        if self.data.get("schedule") == Prescription.Schedule.ONCE:
            self.fields["end_date"].required = False
        for key in ("interval", "active_days", "break_days"):
            self.fields[key].widget.attrs["min"] = 1
        if self.instance.course_id:
            course = self.instance.course
            for key in ("start_date", "end_date"):
                self.fields[key].widget.attrs.update(
                    min=course.start_date.isoformat(), max=course.end_date.isoformat()
                )

    def lock_release(self):
        item = self.cleaned_data.get("medication")
        token = self.cleaned_data.get("release_version")
        if not item and not token:
            self.instance.release_snapshot = {}
            return True
        live = Medication.objects.select_for_update().filter(pk=item.pk).first() if item else None
        current = snapshot(live) if live else None
        try:
            old = RELEASE_SIGNER.unsign_object(token)
        except signing.BadSignature:
            self.add_error(None, "Выберите препарат заново, чтобы проверить выпуск.")
            return False
        if not current or old != current:
            self.add_error(None, release_change(old, current))
            return False
        self.instance.release_snapshot = current
        self.instance.medicine_name = live.name
        return True

    def save_edit(self):
        self.instance.save(update_fields=[*self._meta.fields, "release_snapshot"])
        return self.instance

    def clean_medicine_name(self):
        name = self.cleaned_data["medicine_name"]
        item = self.cleaned_data.get("medication")
        if item:
            return item.name
        if not name:
            raise ValidationError("Выберите препарат или укажите его название.")
        return name

    class Meta:
        model = Prescription
        fields = [
            "medication",
            "medicine_name",
            "dose_text",
            "directions",
            "schedule",
            "interval",
            "active_days",
            "break_days",
            "start_date",
            "end_date",
        ]
        widgets = {
            "start_date": date_input(),
            "end_date": date_input(),
            "directions": forms.Textarea(attrs={"rows": 2}),
        }

    def clean(self):
        data = super().clean()
        kind = data.get("schedule")
        if kind == Prescription.Schedule.ONCE:
            data["end_date"] = data.get("start_date")
        for key, modes in {
            "interval": ("days", "hours"),
            "active_days": ("cycle",),
            "break_days": ("cycle",),
        }.items():
            if kind not in modes:
                data[key] = None
            elif not data.get(key) and key not in self.errors:
                self.add_error(key, "Укажите целое число от 1.")
        a, b = ordered(data)
        c = self.instance.course
        if a and b and not c.start_date <= a <= b <= c.end_date:
            raise ValidationError("Даты назначения должны входить в период курса.")
        return data


DAY_GROUPS = {-1: range(7), -2: range(5), -3: range(5, 7)}


class SlotForm(forms.Form):
    # Round-trip the editor state on validation errors. Only weekday/local_time
    # of non-deleted rows participate in schedule validation and publication.
    weekly_day = forms.CharField(required=False, widget=forms.HiddenInput)
    split_day = forms.CharField(required=False, widget=forms.HiddenInput)
    paused = forms.CharField(required=False, widget=forms.HiddenInput)
    weekday = forms.TypedChoiceField(
        label="Дни",
        coerce=int,
        choices=[(-1, "Каждый день"), (-2, "Будни"), (-3, "Выходные"), *DAYS],
    )
    local_time = forms.TimeField(
        label="Время",
        widget=forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
        input_formats=["%H:%M"],
    )


class BaseSlots(forms.BaseFormSet):
    default_error_messages = {"too_few_forms": "Добавьте хотя бы одно время приёма."}

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        self.pairs = set()
        for row in self.cleaned_data:
            if not row or row.get("DELETE"):
                continue
            day = row["weekday"]
            for d in DAY_GROUPS.get(day, [day]):
                pair = (d, row["local_time"])
                if pair in self.pairs:
                    raise ValidationError("Время повторяется для одного дня недели.")
                self.pairs.add(pair)
        if not self.pairs:
            raise ValidationError("Добавьте хотя бы одно время приёма.")


Slots = forms.formset_factory(
    SlotForm, formset=BaseSlots, extra=0, can_delete=True, min_num=1, validate_min=True
)


def initial_slots(rx):
    by_time = defaultdict(list)
    if rx.pk:
        for day, hour in slot_pairs(rx):
            by_time[hour].append(day)
    initial = []
    for hour, days in by_time.items():
        if rx.schedule == Prescription.Schedule.SPLIT:
            days = [key for key in (-2, -3) if set(days).intersection(DAY_GROUPS[key])]
        elif len(days) == 7:
            days = [-1]
        initial.extend({"weekday": d, "local_time": hour} for d in days)
    return initial


def valid_draft(form, slots):
    ok = form.is_valid()
    if not slots.is_valid() or not ok:
        return False
    rx = form.instance
    groups = {r["weekday"] for r in slots.cleaned_data if r and not r.get("DELETE")}
    if rx.schedule == Prescription.Schedule.SPLIT:
        if groups != {-2, -3}:
            form.add_error("schedule", "Укажите время отдельно для будней и выходных.")
            return False
    elif rx.schedule != Prescription.Schedule.WEEKLY and groups != {-1}:
        form.add_error("schedule", "Для этого расписания не выбирайте отдельные дни недели.")
        return False
    if (
        rx.schedule in (Prescription.Schedule.ONCE, Prescription.Schedule.HOURS)
        and len({hour for _, hour in slots.pairs}) != 1
    ):
        form.add_error("schedule", "Укажите только время первого приёма.")
        return False
    try:
        preview = summary(rx, slots.pairs)
        first = preview["first"]
        if first is None:
            form.add_error(None, "В период назначения нет выбранных дней недели.")
            return False
        if error := publication_error(preview["count"]):
            form.add_error(None, error)
            return False
        # Check interior dates as well, but only after the publication limit.
        for at in planned_events(rx, slots.pairs):
            validate_planned_time(rx, at)
    except ValidationError as error:
        form.add_error(None, error)
        return False
    return True


class MarkForm(forms.Form):
    # Older first-mark forms without a version are valid only before any correction.
    revision = forms.IntegerField(min_value=0, required=False, widget=forms.HiddenInput)
    status = forms.ChoiceField(
        label="Результат",
        choices=MARK_CHOICES,
        widget=forms.RadioSelect,
    )
    actual_at = LocalDateTimeField(
        label="Когда дали препарат",
        required=False,
        widget=datetime_input(),
        validators=[validate_recorded_time],
        help_text="Для пропуска время не сохраняется.",
    )

    def clean_revision(self):
        return self.cleaned_data["revision"] or 0

    def clean_actual_at(self):
        if self.cleaned_data.get("status") != "taken":
            return None
        value = self.cleaned_data["actual_at"]
        if error := actual_time_error(value, None, timezone.now()):
            raise ValidationError(error)
        return value

    def add_mark_error(self, error):
        if isinstance(error, TimeConfirmationRequired):
            self.confirmation_token = error.token
        self.add_error(None, error)


class ChangeMarkForm(forms.Form):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    reason = forms.CharField(
        label="Причина исправления",
        max_length=IntakeCorrection._meta.get_field("reason").max_length,
        widget=forms.Textarea(
            attrs={"rows": 2, "placeholder": "Например, перепутали время приёма"}
        ),
        help_text="Причину увидят все, у кого есть доступ к питомцу.",
        error_messages={"required": "Укажите причину исправления."},
    )


class CorrectionForm(ChangeMarkForm, MarkForm):
    pass


class UndoMarkForm(ChangeMarkForm):
    confirm = forms.BooleanField(
        label="Подтверждаю отмену отметки",
        error_messages={"required": "Подтвердите отмену отметки."},
    )

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("auto_id", "undo_%s")
        super().__init__(*args, **kwargs)
        self.fields["reason"].label = "Причина отмены"
        self.fields["reason"].widget.attrs["placeholder"] = "Например, отметили другой приём"


class CalendarForm(forms.Form):
    date = forms.DateField(label="Дата", widget=date_input())
    mode = forms.ChoiceField(
        label="Вид",
        choices=[("day", "День"), ("week", "Неделя"), ("month", "Месяц")],
        widget=forms.HiddenInput,
    )
    pet = forms.ModelChoiceField(
        label="Питомец", queryset=Pet.objects.none(), required=False, empty_label="Все питомцы"
    )
    course = forms.ModelChoiceField(
        label="Курс", queryset=Course.objects.none(), required=False, empty_label="Все курсы"
    )
    status = forms.ChoiceField(
        label="Статус", choices=[("", "Все статусы"), *STATUS_LABELS.items()], required=False
    )

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        pets = Pet.objects.visible(user)
        self.fields["pet"].queryset = pets
        self.courses = Course.objects.filter(pet__in=pets, deleted_at=None).select_related("pet")
        self.fields["course"].queryset = self.courses

    def course_options(self):
        return [
            {"id": course.pk, "pet": course.pet_id, "label": str(course)} for course in self.courses
        ]

    def clean_date(self):
        d = self.cleaned_data["date"]
        if not MIN_DATE <= d <= MAX_DATE:
            raise ValidationError("Выберите дату с годом от 2 до 9998.")
        return d

    def clean(self):
        data = super().clean()
        pet, course = data.get("pet"), data.get("course")
        if pet:
            self.fields["course"].queryset = self.courses.filter(pet=pet)
            if course and course.pet_id != pet.pk:
                self.add_error("course", "Выбранный курс относится к другому питомцу.")
        return data


class ReportForm(forms.Form):
    report_zone = ZoneField(label="Часовой пояс отчёта")
    start_date = forms.DateField(label="С", widget=date_input())
    end_date = forms.DateField(label="По", widget=date_input())
    course = forms.ModelChoiceField(
        label="Курс",
        queryset=Course.objects.none(),
        required=False,
        empty_label="Все курсы",
        error_messages={
            "invalid_choice": "Курс недоступен. Обновите отчёт и выберите курс заново."
        },
    )

    def __init__(self, *args, pet, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["course"].queryset = pet.courses.filter(deleted_at=None).select_related("pet")

    @classmethod
    def from_report(cls, data):
        """Use the same canonical dates and available courses as the displayed snapshot."""
        form = cls(
            pet=data.pet,
            initial={
                "report_zone": data.report_zone,
                "start_date": data.start,
                "end_date": data.end,
                "course": data.course,
            },
        )
        field = form.fields["course"]
        field.choices = [("", field.empty_label)] + [
            (c.pk, field.label_from_instance(c)) for c in data.courses
        ]
        return form

    def clean(self):
        data = super().clean()
        ordered(data)
        return data
