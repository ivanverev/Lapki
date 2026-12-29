from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from . import on_demand
from .discovery import CandidateSearch
from .downloads import PhotoLoader
from .models import CatalogProposal, Medication
from .normalize import normalize
from .photos import photo_for
from .sources import Reader
from .test_catalog import image
from .tests import record


@override_settings(MEDICATION_AUTO_PHOTOS=True)
class OnDemandTests(TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.enterContext(self.settings(MEDIA_ROOT=Path(temp)))
        self.enterContext(patch.object(on_demand, "_search", CandidateSearch()))
        self.enterContext(patch.object(on_demand, "_loader", PhotoLoader()))
        self.item = normalize(record())
        self.item.layouts = [str(uuid4())]
        self.item.save()
        self.user = get_user_model().objects.create_user("reader")
        self.client.force_login(self.user)
        self.lookup = reverse("medication_lookup", args=[self.item.pk])
        self.listing = reverse("medications")
        self.detail = reverse("medication", args=[self.item.pk])

    @patch.object(Reader, "read")
    def test_only_authenticated_post_with_csrf_can_fetch(self, read):
        self.assertContains(self.client.get(self.listing), f'data-lookup="{self.lookup}"')
        self.assertContains(self.client.get(self.detail), f'data-lookup="{self.lookup}"')
        self.assertEqual(self.client.get(self.lookup).status_code, 405)
        self.assertEqual(Client().post(self.lookup).status_code, 302)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        self.assertEqual(strict.post(self.lookup).status_code, 403)
        read.assert_not_called()
        read.return_value = image()
        response = self.client.post(self.lookup, {"url": "https://example.org/"})
        photo = response.json()["photo"]
        self.assertContains(self.client.get(self.listing), photo["url"])
        self.assertNotContains(self.client.get(self.detail), "data-lookup=")
        self.assertEqual(self.client.post(self.lookup).json()["photo"], photo)
        self.assertEqual(self.client.get(photo["url"])["Content-Type"], "image/webp")
        read.assert_called_once_with(f"/files/{self.item.layouts[0]}", limit=16_000_000)

    @patch.object(Reader, "read")
    def test_disabled_and_non_registry_entries_never_trigger_downloads(self, read):
        with self.settings(MEDICATION_AUTO_PHOTOS=False):
            self.assertNotContains(self.client.get(self.listing), "data-lookup=")
            self.assertIsNone(self.client.post(self.lookup).json()["photo"])
        self.item.from_registry = False
        self.item.save()
        self.assertNotContains(self.client.get(self.detail), "data-lookup=")
        self.assertIsNone(self.client.post(self.lookup).json()["photo"])
        read.assert_not_called()

    @patch.object(Reader, "read", side_effect=TimeoutError)
    def test_busy_and_failed_lookup_do_not_cause_repeated_downloads(self, read):
        with on_demand._busy:
            self.assertEqual(self.client.post(self.lookup).status_code, 202)
            read.assert_not_called()
        for _ in range(2):
            self.assertIsNone(self.client.post(self.lookup).json()["photo"])
        self.assertNotContains(self.client.get(self.listing), "data-lookup=")
        self.assertEqual(read.call_count, 1)
        self.item.layouts = [str(uuid4())]
        self.item.save()
        self.assertContains(self.client.get(self.listing), "data-lookup=")

    @patch.object(Reader, "read")
    def test_concurrent_review_wins(self, read):
        def review(*args, **kwargs):
            Medication.objects.filter(pk=self.item.pk).update(illustration={"contributed": True})
            return image()

        read.side_effect = review
        self.client.post(self.lookup)
        self.item.refresh_from_db()
        self.assertEqual(self.item.illustration, {"contributed": True})

    @patch.object(Reader, "read")
    def test_matching_pharmacy_title_only_creates_a_proposal(self, read):
        self.item.layouts = []
        self.item.save()
        url = "https://gomeovet.ru/catalog1/test/"
        sitemap = f"<urlset><url><loc>{url}</loc><title>Учебный, 5 мл</title></url></urlset>"
        product = '<h1>Учебный 5 мл</h1><meta property="og:image" content="/x.png">'
        read.side_effect = [
            b"",
            sitemap.encode(),
            b"<urlset/>",
            b"<urlset/>",
            product.encode(),
            image(),
        ]
        self.assertIsNone(self.client.post(self.lookup).json()["photo"])
        cache.delete(on_demand.miss_key(self.item))
        self.assertIsNone(self.client.post(self.lookup).json()["photo"])
        self.assertEqual(read.call_count, 6)
        proposal = CatalogProposal.objects.get()
        self.assertTrue(proposal.digest)
        self.assertEqual(proposal.url, url)
        self.assertEqual(proposal.state, CatalogProposal.State.PENDING)
        self.item.refresh_from_db()
        self.assertIsNone(photo_for(self.item, {}))

    @patch.object(Reader, "read")
    def test_manufacturer_name_and_slug_suggest_a_candidate_before_pharmacies(self, read):
        self.item.name = "Шустрик®"
        self.item.producer = "Агроветзащита"
        self.item.layouts = []
        self.item.save()
        url = "https://avzvet.ru/product/shustrik-polivitaminy/"
        sitemap = f"<urlset><url><loc>{url}</loc></url></urlset>"
        product = '<h1>Шустрик поливитамины</h1><div class="product-pic"><img src="/x"></div>'
        read.side_effect = [b"", sitemap.encode(), product.encode(), image()]
        self.assertIsNone(self.client.post(self.lookup).json()["photo"])
        proposal = CatalogProposal.objects.get()
        self.assertEqual((proposal.source, proposal.url), ("avz", url))
        self.assertEqual(read.call_count, 4)
