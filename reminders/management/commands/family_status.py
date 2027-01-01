import hashlib
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from medications.models import Medication, RegistryCheckpoint, SyncRun
from pets.models import Pet
from reminders.diagnostics import digest_uncertain
from reminders.models import Digest, DispatchStatus, Reminder, TelegramAccount


class Command(BaseCommand):
    help = "Локальная диагностика семейного режима без отправки сообщений."

    def add_arguments(self, parser):
        parser.add_argument("--archive", type=Path)
        parser.add_argument("--sha256")
        parser.add_argument("--pet", type=int)
        parser.add_argument("--user", type=int)

    def handle(self, *args, archive, sha256, pet, user, **options):
        if (archive is None) != (sha256 is None) or (pet is None) != (user is None):
            raise CommandError("Укажите обе части пары --archive и --sha256 или --pet и --user.")
        for model in (Reminder, Digest):
            missed = model.objects.filter(state="expired").count()
            blocked = model.objects.filter(stop_reason="blocked").count()
            self.stdout.write(
                f"{model._meta.verbose_name} · истекло {missed}, блокировок {blocked}"
            )
        self.stdout.write(
            f"Заблокированных чатов · {TelegramAccount.objects.filter(blocked=True).count()}"
        )
        status = DispatchStatus.objects.filter(bot=settings.TELEGRAM_BOT_USERNAME).first()
        now = timezone.now()
        if any(
            digest_uncertain(account, status, now) for account in TelegramAccount.objects.iterator()
        ):
            self.stdout.write("Сводки до первого прохода · не хватает данных.")
        current = RegistryCheckpoint.objects.first()
        missing = Medication.objects.filter(missing=True).count()
        last = SyncRun.objects.filter(dry_run=False).first()
        complete = current and current.complete and last and not last.error and last.finished
        state = "сверен" if complete else "полнота не подтверждена"
        self.stdout.write(f"Каталог · {state}, требуют перепроверки {missing}")
        if pet is not None:
            allowed = (
                Pet.objects.filter(pk=pet).filter(owner_id=user).exists()
                or Pet.objects.filter(pk=pet, access__user_id=user).exists()
            )
            self.stdout.write("Доступ есть" if allowed else "Доступ отсутствует или отозван")
        if archive is None:
            self.stdout.write("Резервная копия не проверена.")
            return
        try:
            with archive.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError as exc:
            raise CommandError("Архив недоступен.") from exc
        if actual != sha256.lower():
            raise CommandError("Контрольная сумма архива не совпадает.")
        self.stdout.write("Хэш архива совпадает. Восстановление проверяется отдельно.")
