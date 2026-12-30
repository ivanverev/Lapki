"""Download missing medication images using registry IDs and reviewed references."""

import csv
import hashlib
import subprocess
import sys
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from uuid import UUID

from .models import Medication
from .photos import photo_for, photo_index, save_thumbnail, signature, thumbnail
from .sources import READ_ERRORS, SOURCES, Reader

DATA = Path(__file__).with_name("data")
GALEN = "galen.vetrf.ru"


@lru_cache(maxsize=2)
def references(filename):
    with (DATA / filename).open(encoding="utf-8", newline="") as stream:
        return {row["uuid"]: row for row in csv.DictReader(stream, delimiter="\t")}


def reviewed(item):
    entry = references("photos.tsv").get(item.external_uuid.hex)
    if entry and entry["record"] == signature(item):
        return entry


def layouts(item):
    # A zero page excludes a known wrong attachment for this specific product.
    choice = references("layouts.tsv").get(item.external_uuid.hex)
    files = item.layouts
    if choice:
        preferred = choice["file"]
        page = int(choice["page"])
        if page:
            return [(preferred, page)] if preferred in files else []
        files = [file for file in files if file != preferred]
    return [(file, 1) for file in files[:3]]


def has_photo_source(item):
    return bool(reviewed(item) or layouts(item))


def preview(data, page):
    if data.startswith(b"%PDF-"):
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(Path(__file__).with_name("render_layout.py")),
                    str(page),
                ],
                input=data,
                capture_output=True,
                timeout=12,
                check=True,
            )
        except subprocess.SubprocessError as exc:
            raise ValueError("Не удалось прочитать макет PDF.") from exc
        data = result.stdout
    return thumbnail(BytesIO(data))


class PhotoLoader:
    """Reuse per-host delays and robots rules across a sequence of downloads."""

    def __init__(self):
        self.readers = {}
        self.paused = {}

    def reader(self, host):
        if self.paused.get(host, 0) > monotonic():
            raise ValueError("Источник временно недоступен.")
        if host not in self.readers:
            reader = Reader(host, timeout=6)
            if host != GALEN:
                reader.load_rules()
            self.readers[host] = reader
        return self.readers[host]

    def package(self, entry, host):
        reader = self.reader(host)
        image = entry["image"]
        if image.startswith("@"):
            source = SOURCES[image[1:]]
            _, picture = reader.product(source, entry["source"])
            if not picture:
                raise ValueError("У товара больше нет изображения.")
            original = picture
        else:
            original = reader.read(image, limit=16_000_000)
        if hashlib.sha256(original).hexdigest() != entry["sha256"]:
            raise ValueError("Изображение изменилось, требуется повторная проверка.")
        return original if image.startswith("@") else thumbnail(BytesIO(original))

    def download(self, item):
        error = None
        entry = reviewed(item)
        if entry:
            image = entry["image"]
            host = SOURCES[image[1:]].host if image.startswith("@") else urlsplit(image).hostname
            try:
                return self.package(entry, host), {"source": entry["source"], "kind": entry["kind"]}
            except READ_ERRORS as exc:
                if isinstance(exc, HTTPError):
                    self.pause(host, exc)
                if not layouts(item):
                    raise
                error = exc

        for file_id, page in layouts(item):
            try:
                data = self.reader(GALEN).read(f"/files/{UUID(file_id)}", limit=16_000_000)
                return preview(data, page), {
                    "source": item.source_url,
                    "kind": "label",
                    "layout": file_id,
                    "page": page,
                }
            except READ_ERRORS as exc:
                if isinstance(exc, HTTPError) and self.pause(GALEN, exc):
                    raise
                # A later 404 must not hide a timeout or failed integrity check.
                if error is None or (isinstance(error, HTTPError) and error.code in (404, 410)):
                    error = exc
        if error:
            raise error
        return None

    def pause(self, host, error):
        if error.code in (401, 403, 429, 503):
            self.paused[host] = monotonic() + 900
            return True
        return False

    def load(self, item):
        if not item.from_registry or photo_for(item, photo_index()):
            return False
        result = self.download(item)
        if not result:
            return False
        data, info = result
        info.update(record=signature(item), digest=save_thumbnail(data))
        # Never hold a SQLite transaction open while downloading or rendering.
        # A concurrent review or synchronization takes precedence.
        return bool(
            Medication.objects.filter(
                pk=item.pk,
                synced_at=item.synced_at,
                illustration=item.illustration,
            ).update(illustration=info)
        )
