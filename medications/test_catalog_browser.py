import os
import re
from contextlib import contextmanager
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from pets.models import Pet

from .models import Medication
from .test_catalog import image

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@skipUnless(sync_playwright, "Install Playwright and Chromium for browser tests")
@override_settings(MEDICATION_AUTO_CATALOG=False, MEDICATION_AUTO_PHOTOS=False)
class CatalogBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("reader")
        self.client.force_login(self.owner)
        self.catalog = self.live_server_url + reverse("medications")

    @contextmanager
    def browser_page(self):
        key = settings.SESSION_COOKIE_NAME
        cookie = self.client.cookies[key].value
        with (
            sync_playwright() as playwright,
            playwright.chromium.launch(channel=os.getenv("PLAYWRIGHT_CHROMIUM_CHANNEL")) as browser,
        ):
            context = browser.new_context(viewport={"width": 390, "height": 844})
            context.add_cookies(
                [
                    {
                        "name": key,
                        "value": cookie,
                        "url": self.live_server_url,
                    }
                ]
            )
            page = context.new_page()
            page.set_default_timeout(10000)
            yield page

    def release(self, number, **fields):
        return Medication.objects.create(
            external_uuid=uuid4(),
            name="Пример",
            form="таблетки",
            strength="10 мг",
            number=number,
            species=["кошки"],
            is_current=True,
            **fields,
        )

    def test_scrolling_filters_and_draft_keep_the_selected_release(self):
        for i in range(15):
            Medication.objects.create(
                external_uuid=uuid4(),
                name="А" * 150 if not i else f"А{i}",
                form="гель",
                species=["собаки"],
            )
        self.release("Р-101", group="Первая")
        second = self.release("Р-102", group="Вторая")
        pet = Pet.objects.create(owner=self.owner, name="Луна", species="cat")
        day = timezone.localdate()
        course = pet.courses.create(title="Курс", start_date=day, end_date=day)
        with self.browser_page() as page:
            self.check_tiles(page)
            self.select_release(page, course, second)
            url = page.url
        draft = course.prescriptions.get()
        self.assertEqual(url, self.live_server_url + reverse("rx", args=[draft.pk]))
        self.assertEqual((draft.medication_id, draft.dose_text), (second.pk, "по записи врача"))
        self.assertIsNone(draft.published_at)

    def check_tiles(self, page):
        page.goto(self.catalog)
        tiles = page.locator(".med-card")
        expect(tiles).to_have_count(16)
        expect(tiles.last).to_have_accessible_name(re.compile("Р-101"))
        page.locator("#med-more").scroll_into_view_if_needed()
        expect(tiles).to_have_count(17)
        expect(tiles.last).to_have_accessible_name(re.compile("Р-102"))
        for width in (320, 1366, 390):
            page.set_viewport_size({"width": width, "height": 844})
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            self.assertTrue(
                tiles.evaluate_all("rows => rows.every(r => r.scrollWidth <= r.clientWidth)")
            )

        page.locator("#med-open").click()
        page.locator("#id_species").select_option("cat")
        expect(page.locator("#id_form option")).to_have_count(2)
        page.locator("#id_group").select_option("Вторая")
        expect(tiles).to_have_count(1)
        expect(tiles).to_contain_text("Р-102")
        page.locator("#med-drawer [data-med-reset]").click()
        expect(page.locator("#id_form option")).to_have_count(3)
        expect(tiles).to_have_count(16)

    def select_release(self, page, course, second):
        page.goto(self.live_server_url + reverse("new_rx", args=[course.pk]))
        dose = page.locator("#id_dose_text")
        dose.fill("по записи врача")
        page.locator("#id_medicine_name").fill(second.name)
        page.locator("#med-results button").filter(has_text=second.number).click()
        expect(page.locator("#id_medication")).to_have_value(str(second.pk))
        expect(dose).to_have_value("по записи врача")
        page.locator("#id_slots-0-local_time").fill("09:00")
        page.locator("[data-save]").click()

    @override_settings(MEDICATION_AUTO_PHOTOS=True)
    def test_accessible_caption_changes_only_when_the_new_image_loads(self):
        item = self.release("Р-101")
        with self.browser_page() as page:
            self.check_caption(page, item)

    def check_caption(self, page, item):
        photo = {
            "url": "/package.png",
            "caption": "Другая фасовка",
            "source": "https://example.org/pack",
        }
        page.route("**/lookup/", lambda route: route.fulfill(json={"photo": photo}))
        page.route("**/*.png", lambda r: r.fulfill(body=image(), content_type="image/png"))
        page.route("**/package.png", lambda route: route.abort(), times=1)
        tile = page.locator(".med-card")
        leaflet = {"url": "/document.png", "caption": "Инструкция из реестра"}
        with patch("medications.views.leaflet_for", return_value=leaflet):
            with page.expect_event(
                "requestfailed", predicate=lambda r: r.url.endswith("/package.png")
            ):
                page.goto(self.catalog)
            expect(tile.locator(".med-doc-tag")).to_be_visible()
            expect(tile).to_have_accessible_name(re.compile("Инструкция"))
            expect(tile.locator("img")).to_have_attribute("src", "/document.png")
            page.reload()
            expect(tile).to_have_accessible_name(re.compile("Другая фасовка"))
            expect(tile.locator(".med-doc-tag")).to_have_count(0)
            expect(tile.locator("img")).to_have_attribute("src", "/package.png")
            page.goto(self.live_server_url + reverse("medication", args=[item.pk]))
            expect(page.locator("[data-leaflet]")).to_have_count(0)
            expect(page.locator("figcaption")).to_contain_text(photo["caption"])
            expect(page.locator("figcaption a")).to_have_attribute("href", photo["source"])
            expect(page.locator(".med-package img")).to_have_attribute(
                "alt", f"{photo['caption']} — {item.name}"
            )
