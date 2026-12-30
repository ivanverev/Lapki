import csv
import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from PIL import Image

from medications.models import Medication
from medications.photos import (
    IDENTITY,
    KINDS,
    directory,
    photo_for,
    read_index,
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


def write_template(path, current):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, delimiter=";")
        writer.writerow(["uuid", "name", "record", "kind", "source"])
        fields = ("external_uuid", *IDENTITY, "illustration", "layouts")
        for item in Medication.objects.only(*fields).iterator():
            if current is None or not photo_for(item, current):
                writer.writerow([item.external_uuid, csv_name(item), signature(item), "", ""])


def prepare_photo(folder, row, additions, current):
    uid = UUID(row["uuid"])
    if uid.hex in additions or row["kind"] not in KINDS:
        raise ValueError("Повтор UUID или неизвестный вид изображения.")
    validate_source(row["source"])
    item = Medication.objects.get(external_uuid=uid)
    if csv_name(item) != row["name"] or signature(item) != row["record"]:
        raise ValueError(f"Изменилась карточка {item.name}. Сверьте изображение.")
    if current is not None and photo_for(item, current):
        raise ValueError(f"Уже есть изображение для «{item.name}».")
    data = load_photo(folder, uid)
    digest = hashlib.sha256(data).hexdigest()
    additions[uid.hex] = {
        "record": row["record"],
        "digest": digest,
        "kind": row["kind"],
        "source": row["source"],
    }
    return digest, data


def check_for_changes(index_path, current, additions):
    if read_index(index_path) != current:
        raise ValueError("Индекс изменился во время импорта. Повторите проверку.")
    # A sync or review can complete while the thumbnails are being prepared.
    items = Medication.objects.in_bulk(additions, field_name="external_uuid")
    for uid, entry in additions.items():
        item = items.get(UUID(uid))
        if not item or signature(item) != entry["record"] or photo_for(item, current):
            raise ValueError(f"Карточка {uid} изменилась во время импорта. Повторите проверку.")


class Command(BaseCommand):
    help = "Подготовить шаблон, дополнить или заменить набор иллюстраций справочника."

    def add_arguments(self, parser):
        parser.add_argument("folder", type=Path)
        parser.add_argument(
            "--missing-only",
            action="store_true",
            help="Только карточки без изображения. Сохранить остальные привязки.",
        )
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--template", action="store_true", help="Создать новый photos.csv")
        mode.add_argument("--dry-run", action="store_true", help="Проверить без записи")

    def handle(self, folder, template, dry_run, missing_only, **options):
        path = folder / "photos.csv"
        dest = directory()
        index_path = dest / "index.json"
        line = 0
        try:
            current = read_index(index_path) if missing_only else None
            if template:
                write_template(path, current)
                self.stdout.write(f"Создан {path}")
                return

            additions = {}
            if not dry_run:
                dest.mkdir(parents=True, exist_ok=True)
            staging = nullcontext() if dry_run else TemporaryDirectory(dir=dest)
            with staging as temp, path.open(encoding="utf-8-sig", newline="") as stream:
                for line, row in enumerate(csv.DictReader(stream, delimiter=";"), 2):
                    if not row["kind"] and not row["source"]:
                        continue
                    digest, data = prepare_photo(folder, row, additions, current)
                    if temp:
                        (Path(temp) / f"{digest}.webp").write_bytes(data)
                if not additions:
                    raise ValueError("Нет отмеченных изображений.")
                if temp:
                    if missing_only:
                        check_for_changes(index_path, current, additions)
                    for file in Path(temp).iterdir():
                        file.replace(dest / file.name)
                    index = (current or {}) | additions
                    write_atomic(index_path, json.dumps(index, indent=2).encode())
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
        self.stdout.write(f"{action} изображений — {len(additions)}.")
