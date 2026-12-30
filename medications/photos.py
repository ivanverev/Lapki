"""Local, independently updated pictures of medication packages."""

import hashlib
import json
import re
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.urls import reverse
from PIL import Image, ImageOps

IDENTITY = ("name", "producer", "form", "strength", "package", "number")
KINDS = {
    "pack": "Пример упаковки",
    "archive": "Архивная упаковка",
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
    return photo_info(item, manual) or photo_info(item, item.illustration)


def photo_info(item, entry):
    if not isinstance(entry, dict) or entry.get("record") != signature(item):
        return None
    # Earlier PDF imports used file_id instead of layout.
    attachment = entry.get("layout") or entry.get("file_id")
    if attachment and attachment not in item.layouts:
        return None
    digest = entry.get("digest")
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        return None
    try:
        if entry.get("source") or not entry.get("contributed"):
            validate_source(entry.get("source"))
        caption = "Макет упаковки" if "layout" in entry else KINDS[entry.get("kind")]
        if not (directory() / f"{digest}.webp").is_file():
            return None
    except (ValidationError, KeyError, TypeError, OSError):
        return None
    return {
        "url": reverse("medication_photo", args=[item.pk, digest]),
        "digest": digest,
        "caption": caption,
        "source": entry.get("source", ""),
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
