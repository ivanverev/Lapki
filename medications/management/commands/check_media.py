import hashlib
import re

from django.core.management.base import BaseCommand, CommandError
from PIL import Image

from medications.models import CatalogProposal, Medication
from medications.photos import directory, read_index
from pets.models import Pet


def decode(stream, formats, limit):
    try:
        verify_pixels(stream, formats, limit)
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError) as exc:
        from pathlib import Path

        raise CommandError(
            f"Не удалось декодировать изображение {Path(stream.name).name}."
        ) from exc


def verify_pixels(stream, formats, limit):
    with Image.open(stream, formats=formats) as image:
        if (
            max(image.size) > limit
            or image.width * image.height > 40_000_000
            or getattr(image, "is_animated", False)
        ):
            raise ValueError(f"Недопустимый размер или анимация: {stream.name}")
        image.verify()
    stream.seek(0)
    with Image.open(stream, formats=formats) as image:
        image.load()


class Command(BaseCommand):
    help = (
        "Проверить фотографии питомцев, индексы и файлы локального каталога без обращения к сети."
    )

    def handle(self, *args, **options):
        hashes = set(CatalogProposal.objects.exclude(digest="").values_list("digest", flat=True))
        try:
            for name in ("index.json", "leaflets.json"):
                for entry in read_index(directory() / name).values():
                    hashes.add(entry["digest"])
            for picture in (
                Medication.objects.exclude(illustration={})
                .values_list("illustration", flat=True)
                .iterator()
            ):
                if picture:
                    hashes.add(picture["digest"])
            for digest in hashes:
                if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
                    raise CommandError("Некорректная контрольная сумма изображения.")
                path = directory() / f"{digest}.webp"
                if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                    raise CommandError(f"Контрольная сумма не совпадает для {path.name}")
                with path.open("rb") as stream:
                    decode(stream, ("WEBP",), 500)
            photos = 0
            for pet in Pet.objects.exclude(photo="").only("photo").iterator():
                with pet.photo.open("rb") as stream:
                    decode(stream, ("WEBP", "PNG", "JPEG"), 10000)
                photos += 1
        except (
            Image.DecompressionBombError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            SyntaxError,
        ) as exc:
            raise CommandError(f"Ошибка проверки медиа. {exc}") from exc
        self.stdout.write(
            f"Проверено изображений каталога — {len(hashes)}, фотографий питомцев — {photos}."
        )
