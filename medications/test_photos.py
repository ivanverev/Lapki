import csv
import json
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from .normalize import normalize
from .photos import directory, photo_for, photo_index, signature
from .tests import record


class MedicationPhotoTests(TestCase):
    source = "https://example.org/catalog/product"

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.enterContext(self.settings(MEDIA_ROOT=self.folder / "media"))
        self.client.force_login(get_user_model().objects.create_user("reader"))
        self.item = normalize(record())
        self.item.save()
        self.photo = self.folder / f"{self.item.external_uuid}.png"
        Image.new("RGBA", (800, 400), "white").save(self.photo)
        self.csv = self.folder / "photos.csv"
        self.catalog = reverse("medications")
        self.detail = reverse("medication", args=[self.item.pk])

    def run_import(self, *flags):
        call_command("import_medication_photos", str(self.folder), *flags, stdout=StringIO())

    def prepare(self, kind="pack"):
        self.run_import("--template")
        with self.csv.open(encoding="utf-8-sig", newline="") as stream:
            header, row = csv.reader(stream, delimiter=";")
        self.assertEqual(
            row[:3], [str(self.item.external_uuid), self.item.name, signature(self.item)]
        )
        with self.csv.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream, delimiter=";").writerows([header, [*row[:3], kind, self.source]])

    def test_local_thumbnail_login_and_source(self):
        self.prepare()
        self.run_import("--dry-run")
        self.assertFalse(directory().exists())
        self.run_import()
        url = photo_for(self.item, photo_index())["url"]
        response = self.client.get(self.catalog)
        self.assertContains(response, f'data-photo-src="{url}"')
        self.assertContains(response, f'<noscript><img src="{url}"')
        self.assertContains(response, 'loading="lazy"')
        self.assertNotContains(response, self.source)
        detail = self.client.get(self.detail)
        self.assertContains(detail, f'src="{url}"')
        self.assertContains(detail, f'href="{self.source}"')
        image = self.client.get(url)
        self.assertEqual(image["Content-Type"], "image/webp")
        self.assertIn("private", image["Cache-Control"])
        with Image.open(BytesIO(image.content)) as result:
            self.assertEqual((result.format, result.size), ("WEBP", (500, 250)))
        self.assertEqual(self.client.post(url).status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_later_page_matches_uuid_instead_of_name(self):
        self.prepare("label")
        self.run_import()
        for i in range(16):
            normalize(record(name=f"А{i}")).save()
        normalize(record(name=self.item.name)).save()
        headers = {"X-Requested-With": "XMLHttpRequest"}
        self.assertNotContains(self.client.get(self.catalog), "data-photo-src=")
        next_page = self.client.get(self.catalog, {"page": 2}, headers=headers)
        self.assertContains(next_page, 'class="med-card"', count=2)
        self.assertContains(next_page, "data-photo-src=", count=1)
        self.assertNotContains(next_page, "<noscript><img")
        self.assertContains(self.client.get(self.detail), "Этикетка")

    def test_registry_changes_and_missing_files(self):
        self.prepare()
        self.run_import()
        info = photo_for(self.item, photo_index())
        self.item.status = "Обновлён"
        self.item.save()
        self.assertContains(self.client.get(self.catalog), info["url"])
        original = self.item.package
        self.item.package = "Другая фасовка"
        self.item.save()
        self.assertNotContains(self.client.get(self.catalog), "data-photo-src=")
        self.assertEqual(self.client.get(info["url"]).status_code, 404)
        with self.assertRaises(CommandError):
            self.run_import()
        self.item.package = original
        self.item.save()
        file = directory() / (info["digest"] + ".webp")
        file.write_bytes(b"damaged")
        self.assertEqual(self.client.get(info["url"]).status_code, 404)
        file.unlink()
        self.assertEqual(self.client.get(info["url"]).status_code, 404)
        self.assertNotContains(self.client.get(self.detail), "med-package")

    def test_bad_input_preserves_index(self):
        self.prepare()
        self.run_import()
        snapshot = photo_index()
        original = self.csv.read_text("utf-8")
        for broken in [
            original.replace(self.item.name, "Другой препарат"),
            original.replace(self.source, "javascript:alert(1)"),
            original.replace(";pack;", ";check;"),
            original + original.splitlines(keepends=True)[1],
        ]:
            self.csv.write_text(broken, "utf-8")
            with self.assertRaises(CommandError):
                self.run_import()
        self.csv.write_text(original, "utf-8")
        self.photo.write_bytes(b"not an image")
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertEqual(photo_index(), snapshot)

    def test_invalid_index_and_wrong_url(self):
        self.prepare()
        self.run_import()
        entry = photo_index()[self.item.external_uuid.hex]
        wrong = reverse("medication_photo", args=[self.item.pk, "0" * 64])
        self.assertEqual(self.client.get(wrong).status_code, 404)
        for raw in [
            "{",
            "null",
            json.dumps({self.item.external_uuid.hex: {**entry, "digest": "../invalid"}}),
        ]:
            (directory() / "index.json").write_text(raw, "utf-8")
            self.assertNotContains(self.client.get(self.catalog), "data-photo-src=")
