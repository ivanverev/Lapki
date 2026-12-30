import secrets
from datetime import time, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from pets.models import Observation, Pet, PetAccess
from treatment.demo import NAMES, TAG
from treatment.models import Course, Intake, Prescription, PrescriptionSlot
from treatment.services.schedule import mark, midnight, preview_version, publish


class Command(BaseCommand):
    help = "Создать учебные аккаунты, график и дневник. В локальном демо пароли не нужны."

    def handle(self, *args, **options):
        with transaction.atomic():
            credentials = self.seed()
        if getattr(settings, "LOCAL_DEMO", False):
            if options["verbosity"]:
                self.stdout.write("Учебные роли готовы.")
        elif credentials:
            self.stdout.write("Локальные учебные аккаунты. Сохраните пароли в приватном месте.")
            for name, password in credentials.items():
                self.stdout.write(f"{name}  {password}")
        else:
            self.stdout.write("Демо уже создано. Пароли и данные сохранены.")

    def seed(self):
        users = get_user_model().objects
        existing = users.filter(username__in=NAMES)
        if existing.exists():
            if existing.filter(first_name=TAG).count() == 2:
                return None
            raise CommandError("Имя демопользователя занято. Существующие аккаунты не изменены.")
        demo = getattr(settings, "LOCAL_DEMO", False)
        credentials = {name: None if demo else secrets.token_urlsafe(12) for name in NAMES}
        owner, family = [
            users.create_user(name, password=password, first_name=TAG)
            for name, password in credentials.items()
        ]
        pet = Pet.objects.create(owner=owner, name="Луна", species="cat", breed="Домашняя кошка")
        PetAccess.objects.create(pet=pet, user=family)
        now = timezone.localtime()
        # Anchor the example to four completed groups of three intakes.
        # In the first minutes after midnight use yesterday for the last group.
        minutes = now.hour * 60 + now.minute
        last = now.date() if minutes >= 4 else now.date() - timedelta(days=1)
        limit = minutes if last == now.date() else 1439
        hours = [min(480, limit // 3), min(840, limit * 2 // 3), min(1200, limit)]
        first = last - timedelta(days=3)
        end = last + timedelta(days=1)
        course = Course.objects.create(
            pet=pet, title="Контрольный курс", start_date=first, end_date=end
        )
        for name, dose, times in [
            ("Препарат А", "1 мерная порция", [hours[0], hours[2]]),
            ("Препарат Б", "2 капли", [hours[1]]),
        ]:
            rx = Prescription.objects.create(
                course=course,
                medicine_name=name,
                dose_text=dose,
                directions="Вымышленное назначение для демонстрации сервиса.",
                start_date=first,
                end_date=end,
            )
            for minute in times:
                for day in range(7):
                    PrescriptionSlot.objects.create(
                        prescription=rx, weekday=day, local_time=time(*divmod(minute, 60))
                    )
            publish(rx.pk, user=owner, expected_version=preview_version(rx))
        events = Intake.objects.filter(prescription__course=course)
        for i, row in enumerate(events[:11]):
            author = family if i % 2 else owner
            if i in (4, 7):
                mark(row.pk, author, "skipped")
            else:
                actual = min(row.planned_at + timedelta(minutes=[0, 5, 10, 15][i % 4]), now)
                mark(row.pk, author, "taken", actual)
        for i, (weight, appetite, note) in enumerate(
            [
                ("4.20", "low", "Утром оставила часть корма."),
                ("4.24", "normal", "Съела обычную порцию, играла вечером."),
                ("4.28", "normal", "Спокойно спала, утром была активна."),
                ("4.30", "normal", "Взвесили перед кормлением."),
            ]
        ):
            Observation.objects.create(
                pet=pet,
                author=family if i % 2 else owner,
                observed_at=midnight(first + timedelta(days=i)) + timedelta(minutes=hours[0]),
                weight_kg=weight,
                appetite=appetite,
                activity="normal",
                note=note,
            )
        return credentials
