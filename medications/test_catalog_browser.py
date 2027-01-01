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
from .sync import registry_progress, synchronize
from .test_catalog import image
from .tests import page as registry_page
from .tests import record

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

    @override_settings(MEDICATION_AUTO_CATALOG=True)
    def test_explicit_verification_resumes_and_preserves_tiles(self):
        rows = [record(name=f"Пример {n}") for n in range(31)]

        def fetch(n, **kwargs):
            return registry_page(rows, n)

        synchronize(max_pages=3, delay=0, fetch=fetch)
        with (
            patch("medications.client.fetch", side_effect=fetch) as source,
            self.browser_page() as page,
        ):
            page.goto(self.catalog)
            button = page.locator("[data-verify]")
            expect(button).to_be_visible()
            source.assert_not_called()
            button.click()
            expect(page.locator("#med-list .med-sync")).to_contain_text("Сверено 15 из 31")
            button.click()
            expect(button).to_have_text("Продолжить сверку")
            page.reload()
            expect(page.locator("#med-list .med-sync")).to_contain_text("Сверено 15 из 31")
            button.click()
            expect(button).to_have_count(0, timeout=10000)
            self.assertEqual([c.args[0] for c in source.call_args_list], [1, 2, 3])
            self.assertEqual(page.locator(".med-card").count(), 15)
        self.assertIsNone(registry_progress()["next"])

    def test_long_release_lists_keep_the_grid_compact(self):
        doses = "; ".join(f"{n},75 мг" for n in range(1, 151))
        short = self.release("Р-100")
        long = self.release("Р-101")
        long.strength = doses
        long.package = "10 мл, " * 90 + "150 мл"
        long.is_current = False
        long.save()
        for i in range(15):
            Medication.objects.create(
                external_uuid=uuid4(), name="Янтарь", number=f"Р-{i}", strength=doses
            )
        with self.browser_page() as page:
            page.goto(self.catalog)
            tiles = page.locator(".med-card")
            tile = page.locator(f'.med-card[data-id="{long.pk}"]')
            neighbor = page.locator(f'.med-card[data-id="{short.pk}"]')
            expect(tile).to_contain_text("Рег. номер Р-101")
            expect(tile).to_contain_text("Открыть карточку")
            expect(tile).not_to_contain_text("1,75")
            expect(tile.locator(".med-warning")).to_be_visible()
            page.locator("#med-more").scroll_into_view_if_needed()
            expect(tiles).to_have_count(17)
            expect(tiles.last).to_contain_text("Открыть карточку")
            for theme in ("light", "dark"):
                page.emulate_media(color_scheme=theme)
                expect(page.locator("html")).to_have_attribute("data-bs-theme", theme)
                for width in (1366, 1024, 800, 390, 320):
                    page.set_viewport_size({"width": width, "height": 844})
                    with self.subTest(theme=theme, width=width):
                        columns = page.locator("#med-list .med-grid").evaluate(
                            "e => getComputedStyle(e).gridTemplateColumns.split(' ').length"
                        )
                        self.assertEqual(columns, 4 if width > 700 else 2)
                        self.assertTrue(
                            page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                        )
                        self.assertLess(tile.bounding_box()["height"], 580)
                        self.assertEqual(
                            tile.bounding_box()["height"], neighbor.bounding_box()["height"]
                        )
                        self.assertAlmostEqual(
                            tile.locator(".med-photo").bounding_box()["height"],
                            neighbor.locator(".med-photo").bounding_box()["height"],
                            delta=1,
                        )
                        self.assertTrue(
                            tiles.evaluate_all("""rows => rows.every(card => {
                            const boxes = Array.from(card.children, c => c.getBoundingClientRect()).sort((a,b)=>a.top-b.top);
                            return card.scrollWidth <= card.clientWidth && boxes.every((b,i) => !i || b.top >= boxes[i-1].bottom);
                        })""")
                        )
            page.locator(".med-search input").first.fill("Пример")
            expect(tiles).to_have_count(2)
            expect(tile).to_contain_text("Открыть карточку")
            tile.click()
            expect(page.locator("body")).to_contain_text("150,75 мг")
            expect(page.locator("body")).to_contain_text("150 мл")

    def test_search_filter_values_without_submitting(self):
        for i in range(24):
            self.release(f"Р-{i}", group=f"Берёза {i}")
        with self.browser_page() as page:
            for width in (1366, 390):
                page.set_viewport_size({"width": width, "height": 844})
                page.goto(self.catalog)
                if width < 1000:
                    page.locator("#med-open").click()
                page.locator("#id_group_toggle").click()
                field = page.locator("#id_group_panel input")
                expect(field).to_be_focused()
                field.fill("ничего")
                expect(page.locator("#id_group_panel [role=status]")).to_be_visible()
                expect(page.locator("#id_group")).to_have_value("")
                page.locator("#id_group_panel button").click()
                field.fill("БЕРЕЗА 2")
                page.keyboard.press("ArrowDown")
                page.keyboard.press("Enter")
                expect(page.locator("#id_group")).to_have_value("Берёза 20")
                expect(page.locator(".med-card")).to_have_count(1)
                page.locator("#id_group_toggle").click()
                page.keyboard.press("Escape")
                expect(page.locator("#id_group_panel")).to_be_hidden()
                page.locator(".med-filters [data-med-reset]").click()
                expect(page.locator("#id_group")).to_have_value("")
                expect(page.locator(".med-card")).to_have_count(16)

    def test_next_page_preserves_the_selected_id(self):
        for i in range(9):
            chosen = self.release(f"Р-{i}", package=f"{i} мл")
        pet = Pet.objects.create(owner=self.owner, name="Луна", species="cat")
        day = timezone.localdate()
        course = pet.courses.create(title="Курс", start_date=day, end_date=day)
        with self.browser_page() as page:
            page.goto(self.live_server_url + reverse("new_rx", args=[course.pk]))
            page.locator("#id_medicine_name").fill("Пример")
            expect(page.locator("#med-status")).to_contain_text("9")
            page.locator("#med-next").click()
            expect(page.locator("#med-results button")).to_have_count(9)
            page.locator("#med-results button").last.click()
            expect(page.locator("#id_medication")).to_have_value(str(chosen.pk))
            expect(page.locator("#med-choice")).to_contain_text("8 мл")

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
        page.locator("#id_species_toggle").click()
        page.locator('#id_species_list [data-value="cat"]').click()
        expect(page.locator("#id_form option")).to_have_count(2)
        page.locator("#id_group_toggle").click()
        page.locator("#id_group_panel input").fill("ТОРА")
        page.keyboard.press("Enter")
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
