from itertools import islice
from urllib.error import HTTPError

from django.core.management.base import BaseCommand, CommandError

from medications.downloads import GALEN, PhotoLoader, layouts, reviewed
from medications.models import CatalogProposal, Medication
from medications.normalize import RegistryError
from medications.photos import (
    IDENTITY,
    photo_for,
    photo_index,
    save_thumbnail,
)
from medications.proposals import proposal_key
from medications.sources import READ_ERRORS, SOURCES, Reader
from medications.sync import synchronize


class Command(BaseCommand):
    help = "Загрузить реестр с макетами или собрать предложения из выбранного каталога."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument(
            "--quick", action="store_true", help="Первая страница и до трёх изображений"
        )
        mode.add_argument(
            "--photos-only", action="store_true", help="Догрузить фотографии и макеты"
        )
        mode.add_argument("--source", choices=SOURCES, help="Собрать товары для проверки")
        parser.add_argument(
            "--limit", type=int, help="Ограничить число обрабатываемых товаров или макетов"
        )
        parser.add_argument(
            "--id", type=int, help="Загрузить изображение конкретной карточки с --photos-only"
        )
        parser.add_argument("--all", action="store_true", help="Все новые товары выбранного сайта")
        parser.add_argument(
            "--offset", type=int, default=0, help="Сколько ссылок пропустить в карте сайта"
        )

    def handle(self, **options):
        limit = options["limit"]
        if limit is not None and limit < 1:
            raise CommandError("Лимит должен быть положительным.")
        if options["all"] and (not options["source"] or limit):
            raise CommandError("--all требует --source без --limit.")
        if options["offset"] < 0 or (options["offset"] and not options["source"]):
            raise CommandError("Укажите неотрицательное смещение с --source.")
        if options["id"] is not None and not options["photos_only"]:
            raise CommandError("--id применяется с --photos-only.")
        if options["source"]:
            self.scan(options["source"], None if options["all"] else limit or 10, options["offset"])
            return

        items = Medication.objects.filter(from_registry=True)
        if not options["photos_only"]:
            try:
                run = synchronize(
                    max_pages=1 if options["quick"] else None, progress=self.stdout.write
                )
            except RegistryError as exc:
                raise CommandError(f"Гален · {exc}") from exc
            self.stdout.write(
                f"Сохранено {run.processed} из {run.total} · новых {run.created} · изменений {run.updated}"
            )
            items = items.filter(synced_at__gte=run.started)
        if options["quick"]:
            limit = limit or 3
        if options["id"] is not None:
            items = items.filter(pk=options["id"])
        if not items.exists():
            raise CommandError(
                "Нет записей реестра. Проверьте номер карточки или загрузите реестр."
            )
        self.layouts(items, limit)

    def layouts(self, items, limit):
        loader = PhotoLoader()
        index = photo_index()
        attempted = saved = 0
        # Release the SQLite read cursor before any network waits.
        candidates = items.only(
            *IDENTITY,
            "external_uuid",
            "source_id",
            "from_registry",
            "layouts",
            "illustration",
            "synced_at",
        )
        for item in candidates.order_by("-registered", "pk"):
            if photo_for(item, index) or not (reviewed(item) or layouts(item)):
                continue
            attempted += 1
            try:
                if loader.load(item):
                    self.stdout.write(f"Изображение · №{item.pk} · {item.name}")
                    saved += 1
            except READ_ERRORS as exc:
                if isinstance(exc, HTTPError) and GALEN not in loader.paused:
                    self.stderr.write(f"Пропущено · №{item.pk} · HTTP {exc.code}")
                else:
                    self.report_error(exc, f"№{item.pk}")
            if limit and attempted >= limit:
                break
        self.stdout.write(f"Изображений загружено {saved} из {attempted}.")
        if saved < attempted:
            raise CommandError("Часть изображений не сохранена. Повторите с --photos-only.")

    def scan(self, key, limit, offset):
        source = SOURCES[key]
        reader = Reader(source.host)
        known = set(CatalogProposal.objects.filter(source=key).values_list("url", flat=True))
        attempted = saved = 0
        try:
            reader.load_rules()
            pages = islice(reader.products(source), offset, None)
            for url in islice((page for page in pages if page not in known), limit):
                attempted += 1
                try:
                    name, picture = reader.product(source, url)
                except READ_ERRORS as exc:
                    self.report_error(exc, url)
                    continue
                entry, created = CatalogProposal.objects.get_or_create(
                    key=proposal_key(key, url),
                    defaults={
                        "source": key,
                        "url": url,
                        "name": name,
                        "producer": source.producer,
                        "digest": (lambda data=picture: save_thumbnail(data)) if picture else "",
                    },
                )
                if created:
                    saved += 1
                    status = "с фото" if entry.digest else "без фото"
                    self.stdout.write(f"На проверке №{entry.pk} · {name!r} · {status} · {url}")
        except READ_ERRORS as exc:
            raise CommandError(f"{key} · {exc}") from exc
        self.stdout.write(f"{key} · обработано {attempted} · новых предложений {saved}")
        if attempted and not saved:
            raise CommandError("Проверьте доступность и разметку источника.")

    def report_error(self, exc, record):
        if isinstance(exc, HTTPError) and exc.code in (401, 403, 429, 503):
            raise CommandError(f"Источник остановил загрузку · HTTP {exc.code}") from exc
        self.stderr.write(f"Пропущено · {record} · {exc}")
