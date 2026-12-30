import csv
import json
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from .normalize import normalize
from .photos import directory, leaflet_for, leaflet_signature, photo_for, save_thumbnail
from .tests import record


@override_settings(MEDICATION_AUTO_PHOTOS=True, MEDICATION_AUTO_CATALOG=False)
class LeafletTests(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(self.settings(MEDIA_ROOT=self.base / "media"))
        self.client.force_login(get_user_model().objects.create_user("reader"))
        self.item = normalize(record(instructionList=[{"file": {"name": "Example.pdf"}}]))
        self.item.save()
        self.item.refresh_from_db()
        image = BytesIO()
        Image.new("RGB", (40, 60), "white").save(image, "WEBP")
        self.data = image.getvalue()
        self.file_id = str(uuid4())
        self.entry = {
            "version": leaflet_signature(self.item),
            "file": self.file_id,
            "digest": save_thumbnail(self.data),
        }
        self.index = directory() / "leaflets.json"
        self.index.write_text(json.dumps({self.item.external_uuid.hex: self.entry}), "utf-8")
        self.catalog = reverse("medications")
        self.detail = reverse("medication", args=[self.item.pk])

    def test_preview_has_its_own_caption_and_access_checks(self):
        url = leaflet_for(self.item)["url"]
        listing = self.client.get(self.catalog)
        self.assertContains(listing, f'data-photo-src="{url}"')
        self.assertContains(listing, "Инструкция")
        detail = self.client.get(self.detail)
        self.assertContains(detail, "Инструкция из реестра")
        self.assertContains(detail, f"https://galen.vetrf.ru/files/{self.file_id}")
        self.assertNotContains(detail, "Дизайн, дозировка")
        self.assertEqual(self.client.get(url).content, self.data)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_preview_never_blocks_real_photo_or_missing_only_import(self):
        url = leaflet_for(self.item)["url"]
        self.assertIsNone(photo_for(self.item, {}))
        self.assertContains(self.client.get(self.catalog), "data-lookup=")
        self.assertContains(self.client.get(self.detail), "data-lookup=")
        call_command(
            "import_medication_photos",
            str(self.base),
            template=True,
            missing_only=True,
            stdout=StringIO(),
        )
        with (self.base / "photos.csv").open(encoding="utf-8-sig") as file:
            row = next(csv.DictReader(file, delimiter=";"))
        self.assertEqual(row["uuid"], str(self.item.external_uuid))
        package = BytesIO()
        Image.new("RGB", (50, 50), "green").save(package, "WEBP")
        self.item.illustration = {
            "kind": "foreign",
            "record": row["record"],
            "source": "https://example.org/pack",
            "digest": save_thumbnail(package.getvalue()),
        }
        self.item.save()
        self.assertContains(self.client.get(self.detail), "Зарубежная упаковка")
        self.assertNotContains(self.client.get(self.detail), "data-leaflet")
        self.assertNotContains(self.client.get(self.catalog), url)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_stale_or_invalid_leaflets_are_hidden(self):
        url = leaflet_for(self.item)["url"]
        for field, value in (
            ("from_registry", False),
            ("name", "Changed"),
            ("source_id", uuid4()),
            ("instructions", [{"name": "Replacement.pdf"}]),
            ("updated_at", None),
        ):
            with self.subTest(field=field):
                item = type(self.item).objects.get(pk=self.item.pk)
                setattr(item, field, value)
                self.assertIsNone(leaflet_for(item))
        digest = self.entry["digest"]
        (directory() / f"{digest}.webp").write_bytes(b"corrupt")
        self.assertEqual(self.client.get(url).status_code, 404)
        for key in ("file", "digest"):
            with self.subTest(key=key):
                entry = {**self.entry, key: "../other"}
                self.index.write_text(json.dumps({self.item.external_uuid.hex: entry}), "utf-8")
                self.assertIsNone(leaflet_for(self.item))
