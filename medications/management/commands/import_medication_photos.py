import csv
import hashlib
import json
from pathlib import Path
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from PIL import Image

from medications.models import Medication
from medications.photos import (
    IDENTITY,
    KINDS,
    directory,
    signature,
    thumbnail,
    validate_source,
    write_atomic,
)


def csv_name(item):
    return "'" + item.name if item.name.lstrip().startswith(("=", "+", "-", "@")) else item.name


def load_photo(folder, uid):
    files = [folder / f"{uid}.{ext}" for ext in ("jpg", "png", "webp")]
    matches = [p for p in files if p.is_file()]
    if len(matches) != 1 or matches[0].stat().st_size > 32_000_000:
        raise ValueError(f"Нужен один файл {uid}.jpg, .png или .webp до 32 МБ.")
    return thumbnail(matches[0])


class Command(BaseCommand):
    help = "Подготовить шаблон или заменить набор иллюстраций справочника из локальной папки."

    def add_arguments(self, parser):
        parser.add_argument("folder", type=Path)
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--template", action="store_true", help="Создать новый photos.csv")
        mode.add_argument("--dry-run", action="store_true", help="Проверить без записи")

    def handle(self, folder, template, dry_run, **options):
        path = folder / "photos.csv"
        line = 0
        try:
            if template:
                folder.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8-sig", newline="") as stream:
                    writer = csv.writer(stream, delimiter=";")
                    writer.writerow(["uuid", "name", "record", "kind", "source"])
                    for item in Medication.objects.only("external_uuid", *IDENTITY).iterator():
                        writer.writerow(
                            [item.external_uuid, csv_name(item), signature(item), "", ""]
                        )
                self.stdout.write(f"Создан {path}")
                return

            index = {}
            dest = directory()
            with path.open(encoding="utf-8-sig", newline="") as stream:
                for line, row in enumerate(csv.DictReader(stream, delimiter=";"), 2):
                    if not row["kind"] and not row["source"]:
                        continue
                    uid = UUID(row["uuid"])
                    if uid.hex in index or row["kind"] not in KINDS:
                        raise ValueError("Повтор UUID или неизвестный вид изображения.")
                    validate_source(row["source"])
                    item = Medication.objects.only(*IDENTITY).get(external_uuid=uid)
                    if csv_name(item) != row["name"] or signature(item) != row["record"]:
                        raise ValueError(f"Изменилась карточка {item.name}. Сверьте изображение.")
                    data = load_photo(folder, uid)
                    digest = hashlib.sha256(data).hexdigest()
                    index[uid.hex] = {
                        "record": row["record"],
                        "digest": digest,
                        "kind": row["kind"],
                        "source": row["source"],
                    }
                    if not dry_run:
                        dest.mkdir(parents=True, exist_ok=True)
                        write_atomic(dest / f"{digest}.webp", data)
            if not index:
                raise ValueError("Нет отмеченных изображений.")
            if not dry_run:
                write_atomic(dest / "index.json", json.dumps(index, indent=2).encode())
        except (
            OSError,
            KeyError,
            ValueError,
            TypeError,
            csv.Error,
            ValidationError,
            Medication.DoesNotExist,
            Image.DecompressionBombError,
            SyntaxError,
        ) as exc:
            raise CommandError(f"{path}, строка {line}. {exc}") from exc
        action = "Проверено" if dry_run else "Загружено"
        self.stdout.write(f"{action} изображений — {len(index)}.")
