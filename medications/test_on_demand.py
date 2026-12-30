from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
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
from .photos import photo_for, signature
from .proposals import propose_product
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
    def test_catalog_prioritizes_known_sources_without_downloading(self, read):
        reviewed = normalize(record(name="Упаковка"))
        reviewed.save()
        normalize(record(name="Только поиск")).save()
        entries = {reviewed.external_uuid.hex: {"record": signature(reviewed)}}
        sources = {"photos.tsv": entries, "layouts.tsv": {}}
        with patch("medications.downloads.references", side_effect=sources.__getitem__):
            for headers in ({}, {"x-requested-with": "XMLHttpRequest"}):
                response = self.client.get(self.listing, headers=headers)
                self.assertContains(response, "data-lookup=", count=3)
                self.assertContains(response, "data-photo-priority", count=2)
                priority = {item.pk for item in response.context["page"] if item.photo_priority}
                self.assertEqual(priority, {self.item.pk, reviewed.pk})
            reviewed.name = "Изменённая запись"
            reviewed.save()
            self.assertContains(self.client.get(self.listing), "data-photo-priority", count=1)
        read.assert_not_called()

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
        self.assertNotContains(self.client.get(self.listing), "data-photo-priority")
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
    def test_removed_layouts_fall_back_to_review_only_once(self, read):
        self.item.layouts.append(str(uuid4()))
        self.item.save()
        url = "https://gomeovet.ru/catalog1/other/"
        sitemap = f"<urlset><url><loc>{url}</loc><title>Учебный</title></url></urlset>"
        read.side_effect = [
            HTTPError("", 404, "Missing", {}, None),
            HTTPError("", 410, "Gone", {}, None),
            b"",
            sitemap.encode(),
            b"<urlset/>",
            b"<urlset/>",
            '<h1>Учебный</h1><meta property="og:image" content="/x.png">'.encode(),
            image(),
        ]
        for _ in range(2):
            self.assertIsNone(self.client.post(self.lookup).json()["photo"])
        self.assertEqual(read.call_count, 8)
        proposal = CatalogProposal.objects.get()
        self.assertEqual((proposal.url, proposal.state), (url, CatalogProposal.State.PENDING))
        self.item.refresh_from_db()
        self.assertFalse(self.item.illustration)

    @patch.object(Reader, "read")
    def test_one_missing_attachment_does_not_hide_temporary_failure(self, read):
        self.item.layouts.append(str(uuid4()))
        self.item.save()
        read.side_effect = [TimeoutError(), HTTPError("", 404, "Missing", {}, None)]
        with patch.object(on_demand._search, "find") as search:
            self.assertIsNone(self.client.post(self.lookup).json()["photo"])
            search.assert_not_called()
        self.assertEqual(read.call_count, 2)

    @patch.object(Reader, "load_rules")
    @patch.object(Reader, "product")
    def test_search_skips_rejected_and_empty_results(self, product, rules):
        urls = [f"https://gomeovet.ru/catalog1/{i}/" for i in range(4)]
        rejected, _ = propose_product("gomeovet", urls[0], "Учебный", "", None)
        rejected.state = CatalogProposal.State.REJECTED
        rejected.save()
        titles = {"учебный": [("учебный", url) for url in urls]}
        product.side_effect = [("Учебный", None), ("Учебный 5 мл", image())]
        with patch.object(on_demand._search, "index", return_value=titles):
            for _ in range(2):
                on_demand._search.find(self.item, on_demand._loader)
        self.assertEqual([call.args[1] for call in product.call_args_list], urls[1:3])
        pending = CatalogProposal.objects.get(state=CatalogProposal.State.PENDING)
        self.assertEqual(pending.url, urls[2])

    @patch.object(Reader, "load_rules")
    @patch.object(Reader, "product")
    def test_text_suggestion_and_photo_used_elsewhere_allow_another_match(self, product, rules):
        urls = [f"https://gomeovet.ru/catalog1/{i}/" for i in range(3)]
        propose_product("gomeovet", urls[0], "Учебный", "", None)
        linked, _ = propose_product("gomeovet", urls[1], "Учебный", "", image())
        linked.state = CatalogProposal.State.ACCEPTED
        linked.medication = normalize(record(name="Другая фасовка"))
        linked.medication.save()
        linked.save()
        titles = {"учебный": [("учебный", url) for url in urls]}
        product.return_value = ("Учебный", image())
        with patch.object(on_demand._search, "index", return_value=titles):
            on_demand._search.find(self.item, on_demand._loader)
        product.assert_called_once()
        self.assertEqual(product.call_args.args[1], urls[2])
        self.assertEqual(
            CatalogProposal.objects.get(url=urls[2]).state, CatalogProposal.State.PENDING
        )

    @patch.object(Reader, "load_rules")
    @patch.object(Reader, "product")
    def test_search_stops_after_three_distinct_pages(self, product, rules):
        urls = [f"https://gomeovet.ru/catalog1/{i}/" for i in range(4)]
        titles = {"учебный": [("учебный", url) for url in [urls[0], *urls]]}
        product.side_effect = [
            HTTPError("", 404, "Missing", {}, None),
            ("Другой", image()),
            ("Учебный", None),
        ]
        with patch.object(on_demand._search, "index", return_value=titles):
            on_demand._search.find(self.item, on_demand._loader)
        self.assertEqual([call.args[1] for call in product.call_args_list], urls[:3])
        self.assertFalse(CatalogProposal.objects.exists())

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
