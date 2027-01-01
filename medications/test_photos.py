import csv
import json
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from .normalize import normalize
from .photos import KINDS, directory, photo_for, photo_index, save_thumbnail, signature, thumbnail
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
        self.assertContains(next_page, '<span class="med-caption">Этикетка</span>', html=True)
        self.assertContains(self.client.get(self.detail), "Этикетка")

    def test_tile_and_detail_use_the_same_caption_for_each_source(self):
        attachment = "registry-layout"
        self.item.layouts = [attachment]
        entry = {
            "record": signature(self.item),
            "source": self.source,
            "digest": save_thumbnail(thumbnail(self.photo)),
        }
        cases = [({"kind": kind}, label) for kind, label in KINDS.items()]
        for key in ("layout", "file_id"):
            cases.append(({"kind": "label", key: attachment}, "Макет упаковки"))
        for fields, caption in cases:
            with self.subTest(fields=fields):
                self.item.illustration = {**entry, **fields}
                self.item.save()
                self.assertContains(
                    self.client.get(self.catalog),
                    f'<span class="med-caption">{caption}</span>',
                    html=True,
                )
                self.assertContains(self.client.get(self.detail), caption)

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

    def test_missing_only_template_and_import_preserve_both_sources(self):
        self.prepare()
        self.run_import()
        original = photo_for(self.item, photo_index())
        automatic = normalize(record(name="Загружен из реестра"))
        automatic.illustration = {
            **photo_index()[self.item.external_uuid.hex],
            "record": signature(automatic),
        }
        automatic.save()
        extra = normalize(record(name="Без изображения"))
        extra.save()
        self.csv.unlink()
        self.run_import("--template", "--missing-only")
        with self.csv.open(encoding="utf-8-sig", newline="") as stream:
            header, row = csv.reader(stream, delimiter=";")
        self.assertEqual(row[0], str(extra.external_uuid))
        with self.csv.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream, delimiter=";").writerows([header, [*row[:3], "pack", self.source]])
        Image.new("RGB", (80, 120), "red").save(self.folder / f"{extra.external_uuid}.png")
        self.run_import("--dry-run", "--missing-only")
        self.assertIsNone(photo_for(extra, photo_index()))
        self.run_import("--missing-only")
        index = photo_index()
        self.assertEqual(set(index), {self.item.external_uuid.hex, extra.external_uuid.hex})
        self.assertEqual(photo_for(self.item, index), original)
        self.assertEqual(photo_for(automatic, index)["digest"], original["digest"])
        self.assertNotEqual(photo_for(extra, index)["digest"], original["digest"])
        with self.assertRaisesMessage(CommandError, "Уже есть изображение"):
            self.run_import("--missing-only")
        self.run_import()
        self.assertEqual(set(photo_index()), {extra.external_uuid.hex})

    def test_missing_only_rechecks_automatic_photo_after_template(self):
        self.prepare()
        self.run_import("--missing-only")
        self.item.illustration = photo_index()[self.item.external_uuid.hex]
        self.item.save()
        (directory() / "index.json").unlink()
        for flags in [("--dry-run",), ()]:
            with self.assertRaisesMessage(CommandError, "Уже есть изображение"):
                self.run_import("--missing-only", *flags)
        self.assertFalse((directory() / "index.json").exists())

    def test_import_labels_older_packaging_and_preserves_source(self):
        self.prepare("archive")
        self.run_import("--missing-only")
        detail = self.client.get(self.detail)
        self.assertContains(detail, "Архивное изображение")
        self.assertContains(detail, f'href="{self.source}"')

    def test_missing_only_does_not_override_concurrent_updates(self):
        self.prepare()
        command = "medications.management.commands.import_medication_photos"
        path = directory() / "index.json"

        def change_index(file):
            path.write_text('{"other": {}}', "utf-8")
            return thumbnail(file)

        def change_product(file):
            self.item.package = "Другая фасовка"
            self.item.save()
            return thumbnail(file)

        for update in (change_index, change_product):
            with (
                patch(f"{command}.thumbnail", side_effect=update),
                self.assertRaisesMessage(CommandError, "во время импорта"),
            ):
                self.run_import("--missing-only")
            self.assertEqual(list(directory().iterdir()), [path])
            self.assertEqual(photo_index(), {"other": {}})

    def test_missing_only_fails_closed_on_broken_index(self):
        self.prepare()
        directory().mkdir(parents=True)
        path = directory() / "index.json"
        for raw in ["{", "[]", "null"]:
            path.write_text(raw, "utf-8")
            with self.assertRaises(CommandError):
                self.run_import("--missing-only")
            self.assertEqual(path.read_text("utf-8"), raw)

    def test_broken_second_row_leaves_no_thumbnails(self):
        self.prepare()
        with self.csv.open("a", encoding="utf-8") as stream:
            stream.write("invalid;broken;record;pack;https://example.org/broken\n")
        with self.assertRaisesMessage(CommandError, "строка 3"):
            self.run_import("--missing-only")
        self.assertEqual(list(directory().iterdir()), [])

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
