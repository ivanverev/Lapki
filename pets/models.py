from calendar import monthrange
from datetime import date
from decimal import Decimal
from functools import partial

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, router, transaction
from django.db.models import Q
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone

from .zones import BIRTH_ZONE, LEGACY_ZONE, birthday_today, validate_zone


class TimePreference(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="time_preference"
    )
    zone = models.CharField(max_length=64, default=LEGACY_ZONE, validators=[validate_zone])


def age_unit(number, forms):
    last = number % 10
    if 11 <= number % 100 <= 14:
        word = forms[2]
    elif last == 1:
        word = forms[0]
    else:
        word = forms[1] if 2 <= last <= 4 else forms[2]
    return f"{number} {word}"


class RevisionQuerySet(models.QuerySet):
    def update(self, **kwargs):
        # QuerySet.update() bypasses save(), including for related managers.
        if not kwargs:
            return 0
        if "revision" in kwargs:
            raise ValueError(f"{self.model.__name__} revisions are managed automatically.")
        revision = models.F("revision")
        return super().update(
            revision=models.Case(
                models.When(Q(**kwargs), then=revision),
                default=revision + 1,
                output_field=models.PositiveBigIntegerField(),
            ),
            **kwargs,
        )


class RevisionedModel(models.Model):
    revision = models.PositiveBigIntegerField(default=1, editable=False)

    class Meta:
        abstract = True

    def validate_update(self, current, update_fields):
        """Check related records while the current version is locked."""

    def save(self, *args, using=None, update_fields=None, **kwargs):
        if self._state.adding or self.pk is None:
            return super().save(*args, using=using, update_fields=update_fields, **kwargs)

        using = using or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            current = type(self).objects.using(using).select_for_update().get(pk=self.pk)
            if self.revision != current.revision:
                raise ValueError(f"Cannot save an outdated {self._meta.model_name}.")
            if update_fields is not None:
                update_fields = set(update_fields)
            self.validate_update(current, update_fields)
            changed = any(
                field.value_from_object(self) != field.value_from_object(current)
                for field in self._meta.concrete_fields
                if field.editable
                and field.attname in self.__dict__
                and (update_fields is None or {field.name, field.attname} & update_fields)
            )
            if changed:
                self.revision += 1
                if update_fields is not None:
                    update_fields.add("revision")
            return super().save(*args, using=using, update_fields=update_fields, **kwargs)


class PetQuerySet(RevisionQuerySet):
    def visible(self, user):
        return self.filter(Q(owner=user) | Q(access__user=user)).distinct()


class Pet(RevisionedModel):
    SPECIES = {"cat": "Кошка", "dog": "Собака", "other": "Другое"}

    submission_id = models.UUIDField(null=True, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="pets"
    )
    name = models.CharField("Кличка", max_length=80)
    species = models.CharField("Вид", max_length=8, choices=SPECIES)
    custom_species = models.CharField("Уточните вид животного", max_length=80, blank=True)
    breed = models.CharField("Порода", max_length=100, blank=True)
    birth_date = models.DateField(
        "Дата рождения",
        blank=True,
        null=True,
        validators=[
            MinValueValidator(date(2, 1, 1), "Выберите дату не раньше 01.01.0002."),
            MaxValueValidator(birthday_today, "Дата рождения не может быть в будущем."),
        ],
    )
    sex = models.CharField(
        "Пол", max_length=6, blank=True, choices=[("male", "Самец"), ("female", "Самка")]
    )
    neuter_status = models.CharField(
        "Стерилизация или кастрация",
        max_length=12,
        blank=True,
        choices=[("none", "Не проводилась"), ("spayed", "Стерилизация"), ("neutered", "Кастрация")],
    )
    chronic_conditions = models.TextField("Хронические заболевания", blank=True, max_length=1500)
    allergies = models.TextField("Аллергии", blank=True, max_length=1500)
    photo = models.ImageField("Фотография", upload_to="pet-photos/", blank=True)
    objects = PetQuerySet.as_manager()

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["owner", "submission_id"], name="one_pet_submission")
        ]
        verbose_name = "питомец"
        verbose_name_plural = "Питомцы"

    def __str__(self):
        return self.name

    def get_species_display(self):
        if self.species == "other" and self.custom_species:
            return self.custom_species
        return self.SPECIES.get(self.species, self.species)

    @property
    def breed_summary(self):
        if self.species == "other" and self.custom_species and self.breed:
            return f"{self.custom_species} · {self.breed}"
        return self.breed or self.get_species_display()

    def before_birth(self, at):
        return bool(self.birth_date and timezone.localdate(at, BIRTH_ZONE) < self.birth_date)

    def validate_observation_time(self, at):
        if self.before_birth(at):
            raise ValidationError(
                f"Наблюдение раньше даты рождения питомца ({self.birth_date:%d.%m.%Y}). "
                "Проверьте время записи. Дату рождения учитываем по Екатеринбургу."
            )

    def validate_birth_date_change(self, value):
        value = self._meta.get_field("birth_date").to_python(value)
        if not self.pk or not value or value == self.birth_date:
            return
        # Only current taken marks have actual_at. Include archived courses too.
        first = self.courses.aggregate(at=models.Min("prescriptions__intakes__actual_at"))["at"]
        if first:
            day = timezone.localdate(first, BIRTH_ZONE)
            if value > day:
                raise ValidationError(
                    f"Дата рождения позже первого приёма ({day:%d.%m.%Y}). "
                    "Проверьте дату рождения и историю приёмов."
                )

        planned = self.courses.aggregate(at=models.Min("prescriptions__intakes__planned_at"))["at"]
        if planned and value > timezone.localdate(planned, BIRTH_ZONE):
            raise ValidationError(
                "Дата рождения позже первого планового приёма. Проверьте даты курса и рождения."
            )
        earliest = self.observations.aggregate(at=models.Min("observed_at"))["at"]
        if earliest and value > (day := timezone.localdate(earliest, BIRTH_ZONE)):
            raise ValidationError(
                f"Дата рождения позже первого наблюдения ({day:%d.%m.%Y} по Екатеринбургу). "
                "Проверьте дату рождения и записи в дневнике."
            )

    def validate_update(self, current, update_fields):
        if "birth_date" in self.__dict__ and (
            update_fields is None or "birth_date" in update_fields
        ):
            current.validate_birth_date_change(self.birth_date)

    @property
    def age(self):
        return self.age_on(birthday_today())

    def age_on(self, today):
        birthday = self.birth_date
        if not birthday or today < birthday:
            return ""
        months = (today.year - birthday.year) * 12 + today.month - birthday.month
        if today.day < min(birthday.day, monthrange(today.year, today.month)[1]):
            months -= 1
        if not months:
            return age_unit((today - birthday).days, ("день", "дня", "дней"))
        years, months = divmod(months, 12)
        return " ".join(
            filter(
                None,
                [
                    age_unit(years, ("год", "года", "лет")) if years else "",
                    age_unit(months, ("месяц", "месяца", "месяцев")) if months else "",
                ],
            )
        )

    def delete_photo_after_commit(self, using=None):
        if self.photo:
            transaction.on_commit(
                partial(self.photo.storage.delete, self.photo.name), using=using, robust=True
            )


@receiver(post_delete, sender=Pet)
def remove_deleted_pet_photo(sender, instance, using, **kwargs):
    instance.delete_photo_after_commit(using=using)


class PetAccess(models.Model):
    pet = models.ForeignKey(Pet, on_delete=models.CASCADE, related_name="access")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["pet", "user"], name="one_membership")]
        verbose_name = "доступ"
        verbose_name_plural = "Семейный доступ"

    def __str__(self):
        return f"{self.pet} · {self.user}"


class Observation(RevisionedModel):
    class Level(models.TextChoices):
        LOW = "low", "Ниже обычного"
        NORMAL = "normal", "Как обычно"
        HIGH = "high", "Выше обычного"

    submission_id = models.UUIDField(null=True, editable=False)
    pet = models.ForeignKey(Pet, on_delete=models.CASCADE, related_name="observations")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    observed_at = models.DateTimeField("Дата и время", default=timezone.now)
    weight_kg = models.DecimalField(
        "Вес, кг",
        max_digits=7,
        decimal_places=3,
        blank=True,
        null=True,
        validators=[MinValueValidator(Decimal("0.001"))],
    )
    appetite = models.CharField("Аппетит", choices=Level, max_length=8, blank=True)
    activity = models.CharField("Активность", choices=Level, max_length=8, blank=True)
    note = models.TextField("Комментарий", blank=True, max_length=3000)
    objects = RevisionQuerySet.as_manager()

    class Meta:
        ordering = ["-observed_at", "-pk"]
        verbose_name = "наблюдение"
        verbose_name_plural = "Наблюдения"
        indexes = [models.Index(fields=["pet", "observed_at"])]
        constraints = [
            models.UniqueConstraint(
                fields=["pet", "author", "submission_id"], name="one_observation_submission"
            ),
            models.CheckConstraint(
                condition=Q(weight_kg__isnull=True) | Q(weight_kg__gt=0), name="positive_weight"
            ),
        ]

    def __str__(self):
        return f"{self.pet} · {timezone.localtime(self.observed_at):%d.%m.%Y}"
