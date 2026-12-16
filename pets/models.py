from decimal import Decimal
from functools import partial

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.db.models import Q
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone


class PetQuerySet(models.QuerySet):
    def visible(self, user):
        return self.filter(Q(owner=user) | Q(access__user=user)).distinct()


class Pet(models.Model):
    submission_id = models.UUIDField(null=True, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="pets"
    )
    name = models.CharField("Кличка", max_length=80)
    species = models.CharField(
        "Вид", max_length=8, choices=[("cat", "Кошка"), ("dog", "Собака"), ("other", "Другое")]
    )
    breed = models.CharField("Порода", max_length=100, blank=True)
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


class Observation(models.Model):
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
