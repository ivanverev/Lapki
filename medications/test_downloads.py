import hashlib
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from django.test import TestCase
from PIL import Image
from reportlab.pdfgen.canvas import Canvas

from .downloads import PhotoLoader, layouts, preview, references
from .normalize import normalize
from .photos import photo_for, signature, thumbnail, validate_source
from .sources import SOURCES, Reader
from .test_catalog import command, image
from .tests import record


def attachment(name):
    return {"file": {"id": str(uuid4()), "name": name}}


class DownloadTests(TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.enterContext(self.settings(MEDIA_ROOT=Path(temp)))
        self.item = normalize(record())
        self.item.save()

    def test_reference_data(self):
        for uid, entry in references("photos.tsv").items():
            self.assertEqual(UUID(uid).hex, uid)
            self.assertRegex(entry["record"], r"^[0-9a-f]{64}$")
            self.assertRegex(entry["sha256"], r"^[0-9a-f]{64}$")
            self.assertIn(entry["kind"], ("pack", "label"))
            validate_source(entry["source"])
            link = entry["image"]
            if link.startswith("@"):
                source = SOURCES[link[1:]]
                self.assertEqual(urlsplit(entry["source"]).netloc, source.host)
            else:
                validate_source(link)
                self.assertIsNone(urlsplit(link).username)
        for uid, entry in references("layouts.tsv").items():
            self.assertEqual(UUID(uid).hex, uid)
            self.assertEqual(str(UUID(entry["file"])), entry["file"])
            self.assertIn(entry["page"], ("0", "1", "2", "3"))

    def test_registry_pdf_and_raster_order(self):
        pdf = attachment("pack.PDF")
        jpg = attachment("pack.jpg")
        item = normalize(
            record(secondaryLayoutList=[pdf], layoutList=[jpg, pdf, attachment("a.doc")])
        )
        self.assertEqual(item.layouts, [jpg["file"]["id"], pdf["file"]["id"]])
        override = {"file": item.layouts[1], "page": "2"}
        with patch(
            "medications.downloads.references", return_value={item.external_uuid.hex: override}
        ):
            self.assertEqual(layouts(item), [(item.layouts[1], 2)])
            override["page"] = "0"
            self.assertEqual(layouts(item), [(item.layouts[0], 1)])

    def test_render_selected_page_crop_and_reject_bad_pdf(self):
        stream = BytesIO()
        pdf = Canvas(stream, pagesize=(600, 800))
        pdf.showPage()
        pdf.rect(100, 200, 300, 150, fill=1)
        pdf.save()
        with Image.open(BytesIO(preview(stream.getvalue(), 2))) as result:
            self.assertEqual(result.format, "WEBP")
            self.assertLessEqual(result.width, 500)
            self.assertGreater(result.width, result.height)
        for data in (stream.getvalue(), b"%PDF-broken"):
            with self.assertRaises(ValueError):
                preview(data, 1)

    @patch.object(Reader, "read")
    def test_reviewed_photo_requires_matching_record_and_original(self, read):
        original = image()
        entry = {
            "record": signature(self.item),
            "source": "https://example.org/product/",
            "image": "https://example.org/pack.png",
            "kind": "pack",
            "sha256": hashlib.sha256(original).hexdigest(),
        }
        loader = PhotoLoader()
        with patch(
            "medications.downloads.references",
            side_effect=lambda name: (
                {self.item.external_uuid.hex: entry} if name == "photos.tsv" else {}
            ),
        ):
            read.side_effect = [b"", b"changed", original]
            with self.assertRaises(ValueError):
                loader.load(self.item)
            self.item.refresh_from_db()
            self.assertFalse(self.item.illustration)
            self.assertTrue(loader.load(self.item))
            self.item.refresh_from_db()
            self.assertEqual(photo_for(self.item, {})["source"], entry["source"])
            self.item.package = "Другая"
            self.item.save()
            self.assertFalse(loader.load(self.item))
            self.assertEqual(read.call_count, 3)

    @patch.object(Reader, "read")
    def test_parse_reviewed_shop_and_skip_cached_photo(self, read):
        entry = {
            "source": "https://avzvet.ru/product/test/",
            "image": "@avz",
            "kind": "pack",
            "sha256": hashlib.sha256(thumbnail(BytesIO(image()))).hexdigest(),
        }
        read.side_effect = [
            b"",
            b'<h1>Test</h1><div class="product-pic"><img src="/x"></div>',
            image(),
        ]
        entry["record"] = signature(self.item)
        with patch(
            "medications.downloads.references", return_value={self.item.external_uuid.hex: entry}
        ):
            for _ in range(2):
                command("sync_catalog", "--photos-only")
        self.item.refresh_from_db()
        self.assertEqual(photo_for(self.item, {})["source"], entry["source"])
        self.assertEqual(read.call_count, 3)
