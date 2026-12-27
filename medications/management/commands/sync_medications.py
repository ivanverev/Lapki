from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from medications.normalize import RegistryError
from medications.sync import synchronize


class Command(BaseCommand):
    help = (
        "Обновить локальный каталог из «Галена». До массовой загрузки уточните условия у оператора."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="Предпросмотр без записи препаратов"
        )
        parser.add_argument("--max-pages", type=int, help="Получить только первые N страниц")
        parser.add_argument(
            "--delay", type=int, default=2, help="Пауза между страницами в секундах"
        )

    def handle(self, *args, **options):
        pages = options["max_pages"]
        if (pages is not None and pages < 1) or options["delay"] < 1:
            raise CommandError("Число страниц и пауза должны быть положительными.")
        try:
            run = synchronize(
                dry_run=options["dry_run"],
                max_pages=pages,
                delay=options["delay"],
                preview=self.stdout.write,
            )
        except (RegistryError, DatabaseError) as exc:
            raise CommandError(f"Каталог не изменён. {exc}") from exc
        mode = "Предпросмотр" if run.dry_run else "Сохранено"
        self.stdout.write(
            f"{mode} · страниц {run.pages} · всего в реестре {run.total} · "
            f"новых {run.created} · изменений {run.updated} · без изменений {run.unchanged}"
        )
