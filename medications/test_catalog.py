from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from .models import CatalogProposal, Medication
from .normalize import normalize
from .photos import directory, photo_for
from .sources import SOURCES, Reader
from .sync import synchronize
from .tests import page, record


def image():
    stream = BytesIO()
    Image.new("RGB", (200, 150), "green").save(stream, "PNG")
    return stream.getvalue()


def command(name, *args):
    out = StringIO()
    call_command(name, *args, stdout=out, stderr=StringIO())
    return out.getvalue()


class CatalogImportTests(TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(self.settings(MEDIA_ROOT=Path(root)))
        self.url = reverse("medication_propose")
        self.user = get_user_model().objects.create_user("reader")
        self.client.force_login(self.user)

    def test_resubmit_after_rejection(self):
        from io import BytesIO

        from PIL import Image

        from .proposals import decide

        for color in ("red", "blue", "blue"):
            buf = BytesIO()
            Image.new("RGB", (10, 10), color).save(buf, "PNG")
            self.client.post(
                self.url,
                {
                    "name": "Гель",
                    "picture": SimpleUploadedFile(
                        "box.png", buf.getvalue(), content_type="image/png"
                    ),
                },
            )
            if color == "red":
                decide(CatalogProposal.objects.get().pk, "reject")
        old, new = CatalogProposal.objects.order_by("pk")
        self.assertEqual((old.state, new.state), ("rejected", "pending"))
        self.assertNotEqual(old.digest, new.digest)

    def test_submit_private_then_publish_once(self):
        data = {"name": "Пример", "strength": "5 мг"}
        self.assertContains(self.client.get(self.url, {"name": "Пример"}), "Пример")
        file = SimpleUploadedFile("box.png", image(), content_type="image/png")
        self.assertRedirects(self.client.post(self.url, {**data, "picture": file}), self.url)
        self.client.post(self.url, data)
        proposal = CatalogProposal.objects.get()
        self.assertFalse(Medication.objects.exists())
        self.client.force_login(get_user_model().objects.create_user("second"))
        self.assertNotContains(self.client.get(self.url), "Пример")
        self.assertIn("Пример", command("review_catalog", "--show", str(proposal.pk)))
        command("review_catalog", "--publish", str(proposal.pk))
        item = Medication.objects.get()
        self.assertFalse(item.from_registry)
        self.assertTrue(Medication.objects.search("пример").exists())
        response = self.client.get(reverse("medication", args=[item.pk]))
        self.assertContains(response, "Добавлено вне реестра")
        self.assertNotContains(response, "galen.vetrf.ru")
        self.assertEqual(self.client.get(photo_for(item, {})["url"]).status_code, 200)
        with self.assertRaises(CommandError):
            command("review_catalog", "--publish", str(proposal.pk))
        self.client.logout()
        self.assertEqual(self.client.post(self.url, data).status_code, 302)

    def test_invalid_upload_and_rejection(self):
        for extra in (
            {"picture": SimpleUploadedFile("bad.jpg", b"text")},
            {"url": "http://example.org/"},
        ):
            result = self.client.post(self.url, {"name": "Test", **extra})
            self.assertTrue(result.context["form"].errors)
        self.assertFalse(CatalogProposal.objects.exists())
        self.client.post(self.url, {"name": "Test"})
        entry = CatalogProposal.objects.get()
        command("review_catalog", "--reject", str(entry.pk))
        self.assertFalse(Medication.objects.exists())
        self.assertContains(self.client.get(self.url), "Отклонено")

    @patch("medications.sources.Reader.read")
    @patch("medications.client.fetch")
    def test_quick_registry_download_and_refresh(self, fetch, read):
        file_id = str(uuid4())
        row = record(layoutList=[{"file": {"id": file_id, "name": "test.JPEG"}}])
        fetch.return_value = page([row])
        read.return_value = image()
        command("sync_catalog", "--quick")
        item = Medication.objects.get()
        read.assert_called_once_with(f"/files/{file_id}", limit=16_000_000)
        self.assertEqual(photo_for(item, {})["caption"], "Макет упаковки")
        command("sync_catalog", "--quick")
        self.assertEqual(read.call_count, 1)
        row["product"]["layoutList"] = []
        command("sync_catalog")
        item.refresh_from_db()
        self.assertIsNone(photo_for(item, {}))

    def test_foreign_catalog_is_pending_until_linked(self):
        row = record(name="Пример", producerList=[{"name": SOURCES["avz"].producer}])
        item = normalize(row)
        item.save()
        url = "https://avzvet.ru/product/test/"
        sitemap = f"<urlset><url><loc>{url}</loc></url></urlset>".encode()
        product = '<h1>Пример</h1><div class="product-pic"><img src="/pack.jpg"></div>'.encode()
        with patch.object(
            Reader, "read", side_effect=[b"", sitemap, product, image(), b"", sitemap]
        ):
            for _ in range(2):
                command("sync_catalog", "--source", "avz", "--limit", "1")
        entry = CatalogProposal.objects.get()
        self.assertEqual(entry.name, "Пример")
        self.assertIsNone(photo_for(item, {}))
        command("review_catalog", "--link", str(entry.pk), str(item.pk), "--verified")
        synchronize(fetch=lambda n: page([row]))
        item.refresh_from_db()
        self.assertEqual(photo_for(item, {})["source"], url)
        self.assertEqual(Medication.objects.count(), 1)
        self.assertEqual(len(list(directory().glob("*.webp"))), 1)

    def test_rare_product_without_image_and_bounded_scan(self):
        links = [
            "https://www.vetlek.ru/shop/?gid=1&amp;id=5",
            "https://www.vetlek.ru/shop/?gid=1&amp;id=7",
        ]
        rows = "".join(f"<url><loc>{url}</loc></url>" for url in links)
        sitemap = f"<urlset>{rows}</urlset>".encode()
        product = "<h1>Редкий препарат</h1>".encode("cp1251")
        with patch.object(Reader, "read", side_effect=[b"", sitemap, product]):
            command("sync_catalog", "--source", "vetlek", "--limit", "1")
        entry = CatalogProposal.objects.get()
        self.assertEqual(entry.name, "Редкий препарат")
        self.assertFalse(entry.digest)
        self.assertTrue(entry.url.endswith("&id=5"))

    def test_reject_foreign_host_and_handle_bad_images(self):
        reader = Reader(SOURCES["nita"].host)
        for link in ("//other.example/path", "http://pets.nita-farm.ru/", "file:///test"):
            with self.assertRaises(ValueError):
                reader.absolute(link)
        normalize(record(layoutList=[{"file": {"id": str(uuid4()), "name": "a.png"}}])).save()
        with patch.object(Reader, "read", return_value=b"invalid"), self.assertRaises(CommandError):
            command("sync_catalog", "--photos-only")
        self.assertEqual(Medication.objects.get().illustration, {})
