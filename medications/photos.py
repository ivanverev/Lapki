"""Local, independently updated pictures of medication packages."""

import hashlib
import json
import re
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.urls import reverse
from PIL import Image, ImageOps

IDENTITY = ("name", "producer", "form", "strength", "package", "number")
KINDS = {
    "pack": "Пример упаковки",
    "archive": "Архивное изображение",
    "label": "Этикетка",
    "variant": "Другая фасовка",
    "foreign": "Зарубежная упаковка",
}
validate_source = URLValidator(schemes=["https"])


def directory():
    return Path(settings.MEDIA_ROOT) / "medications"


def signature(item):
    values = [getattr(item, field) for field in IDENTITY]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def read_index(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise TypeError("Повреждён индекс изображений.")
    return data


@lru_cache(maxsize=2)
def _read_index(path, modified, size):
    # Import replaces the complete file. Never expose a partly written index.
    return read_index(path)


def photo_index():
    return _index("index.json")


def _index(filename):
    path = directory() / filename
    try:
        stat = path.stat()
        return _read_index(path, stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError, TypeError):
        return {}


def photo_for(item, index):
    manual = index.get(item.external_uuid.hex)
    picture = item.illustration
    if (
        isinstance(manual, dict)
        and isinstance(picture, dict)
        and picture.get("replaces")
        and picture["replaces"] == manual.get("digest")
    ):
        return photo_info(item, picture) or photo_info(item, manual)
    return photo_info(item, manual) or photo_info(item, item.illustration)


def photo_info(item, entry):
    if not isinstance(entry, dict) or entry.get("record") != signature(item):
        return None
    # Earlier PDF imports used file_id instead of layout.
    attachment = entry.get("layout") or entry.get("file_id")
    if attachment and attachment not in item.layouts:
        return None
    try:
        if entry.get("source") or not entry.get("contributed"):
            validate_source(entry.get("source"))
        caption = "Макет упаковки" if attachment else KINDS[entry.get("kind")]
    except (ValidationError, KeyError, TypeError):
        return None
    return _preview(item, entry.get("digest"), caption, entry.get("source", ""))


def leaflet_signature(item):
    fields = [signature(item), str(item.source_id), str(item.updated_at), item.instructions]
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def leaflet_for(item):
    # A document is display-only. Keep missing-only imports and photo discovery active.
    entry = _index("leaflets.json").get(item.external_uuid.hex)
    if not isinstance(entry, dict) or not item.from_registry or not item.instructions:
        return None
    if not item.source_id or entry.get("version") != leaflet_signature(item):
        return None
    try:
        file_id = UUID(str(entry.get("file")))
    except ValueError:
        return None
    source = f"https://galen.vetrf.ru/files/{file_id}"
    return _preview(item, entry.get("digest"), "Инструкция из реестра", source)


@lru_cache(maxsize=4096)
def verified_digest(path, inode, modified, changed, size):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _preview(item, digest, caption, source):
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        return None
    try:
        path = directory() / f"{digest}.webp"
        stat = path.stat()
        if (
            verified_digest(path, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
            != digest
        ):
            return None
    except OSError:
        return None
    return {
        "url": reverse("medication_photo", args=[item.pk, digest]),
        "digest": digest,
        "caption": caption,
        "source": source,
    }


def thumbnail(stream):
    with Image.open(stream, formats=("JPEG", "PNG", "WEBP")) as image:
        if image.width * image.height > 40_000_000 or getattr(image, "is_animated", False):
            raise ValueError("Нужно статичное изображение до 40 Мп.")
        image.thumbnail((500, 500), Image.Resampling.LANCZOS)
        rgba = ImageOps.exif_transpose(image).convert("RGBA")
        cover = Image.new("RGB", rgba.size, "white")
        cover.paste(rgba, mask=rgba.getchannel("A"))
        output = BytesIO()
        cover.save(output, "WEBP", quality=84)
        return output.getvalue()


def write_atomic(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def save_thumbnail(data):
    digest = hashlib.sha256(data).hexdigest()
    directory().mkdir(parents=True, exist_ok=True)
    write_atomic(directory() / f"{digest}.webp", data)
    return digest
