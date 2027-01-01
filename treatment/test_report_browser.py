import csv
import os
from datetime import timedelta
from unittest import skipUnless
from urllib.parse import parse_qs, urlencode, urlsplit
from zipfile import ZipFile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from django.utils import timezone

from pets.models import Pet

from .services.schedule import midnight
from .test_report_snapshot import document_text, read_sheet

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@skipUnless(sync_playwright, "Install Playwright and Chromium for browser tests")
class ReportBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        owner = get_user_model().objects.create_user("owner")
        self.client.force_login(owner)
        self.pet = Pet.objects.create(owner=owner, name="Луна", species="cat")
        self.other = Pet.objects.create(owner=owner, name="Туча", species="dog")
        self.day = timezone.localdate() - timedelta(days=2)
        self.url = self.live_server_url + reverse("report", args=[self.pet.pk])
        start, end = self.day - timedelta(days=1), self.day + timedelta(days=1)
        at = midnight(self.day)
        for title, medicine, seconds in (
            ("Основной", "Альфа", [-1, 0, 86399, 86400]),
            ("Другой", "Бета", [3600]),
        ):
            course = self.pet.courses.create(title=title, start_date=start, end_date=end)
            rx = course.prescriptions.create(
                medicine_name=medicine,
                dose_text="1 мл",
                start_date=start,
                end_date=end,
                published_at=midnight(start),
            )
            for second in seconds:
                rx.intakes.create(planned_at=at + timedelta(seconds=second))
            if title == "Основной":
                self.course = course
        for second, note in [(-1, "Вчера"), (0, "Утро"), (86399, "Вечер"), (86400, "Завтра")]:
            self.pet.observations.create(
                author=owner, observed_at=at + timedelta(seconds=second), note=note
            )
        self.other.observations.create(author=owner, observed_at=at, note="Чужая запись")

    def open_report(self, *, javascript=True):
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch(channel=os.getenv("PLAYWRIGHT_CHROMIUM_CHANNEL"))
        self.addCleanup(browser.close)
        context = browser.new_context(java_script_enabled=javascript)
        key = settings.SESSION_COOKIE_NAME
        context.add_cookies(
            [{"name": key, "value": self.client.cookies[key].value, "url": self.live_server_url}]
        )
        page = context.new_page()
        page.set_default_timeout(10000)
        page.goto(self.url)
        return page

    def test_weight_links_use_report_dates(self):
        from datetime import UTC, datetime
        from zoneinfo import ZoneInfo

        self.pet.observations.all().delete()
        at = datetime(2024, 10, 26, 23, 30, tzinfo=UTC)
        instants = [at + timedelta(hours=h) for h in (0, 1, 2)]
        for i, t in enumerate(instants):
            self.pet.observations.create(author=self.pet.owner, observed_at=t, weight_kg=4 + i)
        page = self.open_report()
        for zone in ("Europe/Berlin", "America/New_York"):
            page.goto(self.url + "?start_date=2024-10-25&end_date=2024-10-28&report_zone=" + zone)
            page.wait_for_selector("#weight .point")
            for i, t in enumerate(instants):
                page.locator("#weight .point").nth(i).click(force=True)
                page.wait_for_url(
                    "**#day-" + str(t.astimezone(ZoneInfo(zone)).date()), timeout=2500
                )

    def test_history_after_account_switch_and_revocation(self):
        from django.test import Client

        member = get_user_model().objects.create_user("family")
        stranger = get_user_model().objects.create_user("stranger")
        access = self.pet.access.create(user=member)
        key = settings.SESSION_COOKIE_NAME
        cookies = []
        for user in (self.pet.owner, member, stranger):
            client = Client()
            client.force_login(user)
            cookies.append(
                {"name": key, "value": client.cookies[key].value, "url": self.live_server_url}
            )
        url = self.live_server_url + reverse("pet", args=[self.pet.pk])
        revoke = reverse("revoke", args=[self.pet.pk, access.pk])
        with (
            sync_playwright() as pw,
            pw.chromium.launch(
                channel=os.getenv("PLAYWRIGHT_CHROMIUM_CHANNEL"),
                ignore_default_args=["--disable-back-forward-cache"],
            ) as browser,
        ):
            owner = browser.new_context()
            owner.add_cookies([cookies[0]])
            admin = owner.new_page()
            admin.goto(url)
            for switch in (True, False):
                context = browser.new_context(viewport={"width": 390, "height": 844})
                context.add_cookies([cookies[1]])
                page = context.new_page()
                page.goto(url)
                expect(page.locator("h1")).to_contain_text("Луна")
                page.goto(self.live_server_url + reverse("pets"))
                if switch:
                    context.add_cookies([cookies[2]])
                else:
                    with admin.expect_navigation():
                        admin.locator(f'form[action="{revoke}"]').evaluate("f=>f.submit()")
                page.go_back()
                expect(page.locator("body")).not_to_contain_text("Луна")
                self.assertEqual(context.request.get(url).status, 404)
                context.close()

    def test_private_back_and_failed_replacement(self):
        from io import BytesIO

        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (20, 20), "red").save(buf, "PNG")
        from django.test import Client

        key = settings.SESSION_COOKIE_NAME
        cookies = []
        for _ in range(2):
            client = Client()
            client.force_login(self.pet.owner)
            cookies.append(client.cookies[key].value)
        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch(
            channel=os.getenv("PLAYWRIGHT_CHROMIUM_CHANNEL"),
            ignore_default_args=["--disable-back-forward-cache"],
        )
        self.addCleanup(browser.close)
        for width in (390, 1280):
            context = browser.new_context(viewport={"width": width, "height": 850})
            context.add_cookies(
                [{"name": key, "value": cookies.pop(), "url": self.live_server_url}]
            )
            page = context.new_page()
            page.goto(self.live_server_url + reverse("edit_pet", args=[self.pet.pk]))
            file = page.locator('input[name="photo"]')
            for data in (buf.getvalue(), b"bad", buf.getvalue()):
                file.set_input_files({"name": "test.jpg", "mimeType": "image/jpeg", "buffer": data})
                if data == b"bad":
                    expect(page.locator("#crop [role=alert]")).to_be_visible()
                    expect(page.locator("#apply-photo")).to_be_disabled()
                else:
                    expect(page.locator("#apply-photo")).to_be_enabled()
            page.locator("#apply-photo").click()
            expect(page.locator("#crop")).not_to_be_visible()
            url = self.live_server_url + reverse("pet", args=[self.pet.pk])
            response = page.goto(url)
            self.assertIn("no-store", response.headers["cache-control"])
            page.locator('form[action$="/logout/"]').evaluate("f=>f.submit()")
            page.wait_for_url("**/login/**")
            page.go_back()
            page.wait_for_url("**/login/**")
            expect(page.locator("body")).not_to_contain_text("Луна")
            context.close()

    def select_day(self, page, *, javascript=True):
        suffix = "_display" if javascript else ""
        text = self.day.strftime("%d.%m.%Y") if javascript else str(self.day)
        for field in ("start_date", "end_date"):
            page.locator(f"#id_{field}{suffix}").fill(text)
        page.locator("#id_course").select_option(str(self.course.pk))

    def choose_format(self, page, fmt):
        page.locator("#export summary").click()
        page.locator(f'#export button[formaction$="/{fmt}/"]').click()

    def download(self, page, fmt):
        with page.expect_download() as result:
            self.choose_format(page, fmt)
        file = result.value
        self.assertTrue(file.suggested_filename.endswith(f"_{self.day}_{self.day}.{fmt}"))
        return file.path()

    def check_csv(self, path):
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream, delimiter=";"))
        self.assertEqual({r["Питомец"] for r in rows}, {"Луна"})
        self.assertEqual(
            [(r["План"], r["Курс"], r["Препарат"]) for r in rows if r["Тип"] == "Приём"],
            [
                (f"{self.day}T{hour}+05:00", "Основной", "Альфа")
                for hour in ("00:00:00", "23:59:59")
            ],
        )
        self.assertEqual(
            [r["Комментарий"] for r in rows if r["Тип"] == "Дневник"], ["Утро", "Вечер"]
        )

    def check_preview(self, page):
        heading = page.locator(".report-heading")
        self.assertIn("Луна", heading.inner_text())
        self.assertIn("Основной", heading.inner_text())
        self.assertEqual(heading.get_attribute("data-start"), str(self.day))
        self.assertEqual(heading.get_attribute("data-end"), str(self.day))
        self.assertEqual(
            page.locator(".journal time").all_inner_texts(), ["00:00", "00:00", "23:59", "23:59"]
        )
        journal = page.locator(".journal").inner_text()
        self.assertIn("Утро", journal)
        self.assertIn("Вечер", journal)
        self.assertNotIn("Бета", page.locator("main").inner_text())

    def test_download_edited_filters_without_submitting_preview(self):
        page = self.open_report()
        heading = page.locator(".report-heading")
        self.assertIn("Все курсы", heading.inner_text())
        today = timezone.localdate()
        self.assertEqual(heading.get_attribute("data-start"), str(today - timedelta(days=29)))
        self.assertEqual(heading.get_attribute("data-end"), str(today))
        self.assertTrue(heading.locator("time").get_attribute("datetime"))
        self.select_day(page)
        self.assertTrue(page.locator("#report-stale").is_visible())
        self.assertIn("Все курсы", heading.inner_text())
        self.assertEqual(page.locator("#export summary").inner_text(), "Обновить и скачать")
        self.check_csv(self.download(page, "csv"))
        page.wait_for_url(self.url + "?**")
        self.check_preview(page)
        self.assertTrue(page.locator("#report-stale").is_hidden())

    def test_course_search_keyboard_empty_state_and_mobile_layout(self):
        page = self.open_report()
        page.set_viewport_size({"width": 360, "height": 720})
        page.goto(self.live_server_url + reverse("new_course", args=[self.pet.pk]))
        toggle = page.locator("#id_schedule_zone_toggle")
        self.assertIn("Екатеринбург", toggle.inner_text())
        toggle.click()
        search = page.get_by_role("combobox", name="Поиск часового пояса")
        search.fill("Несуществующий город")
        self.assertTrue(page.get_by_text("Ничего не найдено.", exact=False).is_visible())
        search.press("Enter")
        self.assertTrue(search.is_visible())
        search.press("Escape")
        self.assertTrue(toggle.evaluate("el => el === document.activeElement"))
        self.assertEqual(page.locator("#id_schedule_zone").input_value(), "Asia/Yekaterinburg")
        toggle.click()
        search.fill("герман")
        options = page.locator(".zone-list [role=option]")
        self.assertIn("Берлин · Германия", options.all_text_contents())
        search.fill("екат")
        self.assertEqual(options.all_text_contents(), ["Екатеринбург · Россия"])
        box = page.locator(".zone-panel").bounding_box()
        self.assertGreaterEqual(box["x"], 0)
        self.assertLessEqual(box["x"] + box["width"], 360)
        search.fill("ново")
        search.press("ArrowDown")
        self.assertIn("Новосибирск", page.locator(".zone-list .active").inner_text())
        search.press("Enter")
        self.assertEqual(page.locator("#id_schedule_zone").input_value(), "Asia/Novosibirsk")
        self.assertTrue(search.is_hidden())

    def test_timezone_select_without_javascript(self):
        page = self.open_report(javascript=False)
        zone = page.locator("#id_report_zone")
        self.assertTrue(zone.is_visible())
        zone.select_option(label="Москва · Россия")
        page.locator("#report-filters button").click()
        self.assertIn("Москва", page.locator(".report-heading").inner_text())
        self.assertEqual(zone.input_value(), "Europe/Moscow")

    def test_personal_setting_and_course_clock_are_independent(self):
        page = self.open_report()
        page.locator("footer a").click()
        page.locator("#id_zone_toggle").click()
        search = page.get_by_role("combobox", name="Поиск часового пояса")
        search.fill("мОсК")
        self.assertEqual(
            page.locator(".zone-list [role=option]").all_text_contents(), ["Москва · Россия"]
        )
        search.press("Enter")
        self.assertEqual(page.locator("#id_zone").input_value(), "Europe/Moscow")
        page.locator("form button[data-save]").click()
        page.wait_for_url(self.live_server_url + "/")
        self.assertEqual(page.locator("body").get_attribute("data-zone"), "Europe/Moscow")
        page.goto(self.live_server_url + reverse("new_rx", args=[self.course.pk]))
        self.assertEqual(
            page.locator("body").get_attribute("data-input-zone"), "Asia/Yekaterinburg"
        )
        page.clock.set_fixed_time("2026-12-20T19:05:00Z")
        page.locator("#slots .clock-field button").first.click()
        page.locator("#clock-picker").get_by_text("Сейчас").click()
        page.locator("#clock-picker").get_by_text("Готово").click()
        self.assertEqual(page.locator("#id_slots-0-local_time").input_value(), "00:05")
        page.goto(self.live_server_url + reverse("observe", args=[self.pet.pk]))
        page.locator(".clock-field button").first.click()
        page.locator("#clock-picker").get_by_text("Сейчас").click()
        page.locator("#clock-picker").get_by_text("Готово").click()
        self.assertEqual(page.locator(".clock-field input").first.input_value(), "22:05")

    def test_report_timezone_is_a_filter_for_preview_csv_and_print(self):
        page = self.open_report()
        page.locator("#id_report_zone_toggle").click()
        search = page.get_by_role("combobox", name="Поиск часового пояса")
        search.fill("моск")
        page.get_by_role("option", name="Москва · Россия").click()
        self.assertTrue(page.locator("#report-stale").is_visible())
        self.select_day(page)
        with self.download(page, "csv").open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream, delimiter=";"))
        self.assertEqual(
            [r["План"] for r in rows if r["Тип"] == "Приём"],
            [f"{self.day}T21:59:59+03:00", f"{self.day}T22:00:00+03:00"],
        )
        page.wait_for_url(self.url + "?**")
        self.assertEqual(
            page.locator(".report-heading").get_attribute("data-zone"), "Europe/Moscow"
        )
        self.assertTrue(page.locator("#report-stale").is_hidden())
        page.locator("#report-print").click()
        page.wait_for_url("**/print/?**")
        self.assertIn("Москва", page.locator(".report-heading").inner_text())
        self.assertEqual(
            page.locator(".journal time").all_inner_texts(), ["21:59", "21:59", "22:00", "22:00"]
        )

    def test_documents_and_workbook_use_edited_filters(self):
        page = self.open_report()
        for fmt in ("pdf", "docx", "xlsx"):
            with self.subTest(fmt=fmt):
                page.goto(self.url)
                self.select_day(page)
                path = self.download(page, fmt)
                page.wait_for_url(self.url + "?**")
                if fmt == "xlsx":
                    with ZipFile(path) as book:
                        self.assertEqual(
                            [(r["B"], r["C"]) for r in read_sheet(book, 4)],
                            [("Основной", "Альфа")] * 2,
                        )
                        self.assertEqual([r["E"] for r in read_sheet(book, 5)], ["Утро", "Вечер"])
                else:
                    text = " ".join(document_text(fmt, path.read_bytes()).split())
                    self.assertEqual(text.count("Альфа · 1 мл Основной"), 2)
                    for word in ("Утро", "Вечер"):
                        self.assertIn(word, text)
                    for word in ("Бета", "Вчера", "Завтра", "Чужая запись"):
                        self.assertNotIn(word, text)

    def test_calendar_mode_links_keep_position_date_and_filters(self):
        page = self.open_report()
        params = {
            "date": self.day.isoformat(),
            "pet": str(self.pet.pk),
            "course": str(self.course.pk),
            "status": "due",
        }
        page.goto(
            self.live_server_url + reverse("calendar") + "?" + urlencode(dict(params, mode="month"))
        )
        header = page.locator(".calendar-header")
        links = header.locator(".seg a")
        for theme in ("light", "dark"):
            page.emulate_media(color_scheme=theme)
            page.wait_for_selector(f"html[data-bs-theme={theme}]")
            for width in (1920, 1366, 960, 800, 680, 390):
                page.set_viewport_size({"width": width, "height": 820})
                reference = None
                for mode, next_index in [("month", 1), ("week", 2), ("day", 0), ("month", None)]:
                    with self.subTest(theme=theme, width=width, mode=mode):
                        page.evaluate("document.fonts.ready")
                        self.assertEqual(page.locator("html").get_attribute("data-bs-theme"), theme)
                        self.assertEqual(links.count(), 3)
                        self.assertEqual(
                            parse_qs(urlsplit(page.url).query),
                            {k: [v] for k, v in dict(params, mode=mode).items()},
                        )
                        self.assertEqual(
                            links.nth(("month", "week", "day").index(mode)).get_attribute(
                                "aria-current"
                            ),
                            "page",
                        )
                        box = header.locator(".seg").bounding_box()
                        bounds = header.bounding_box()
                        position = (box["x"] - bounds["x"], box["y"] - bounds["y"])
                        if reference is None:
                            reference = position
                        for value, expected in zip(position, reference):
                            self.assertAlmostEqual(value, expected, delta=1)
                        if width > 600:
                            self.assertAlmostEqual(
                                box["x"] + box["width"], bounds["x"] + bounds["width"], delta=1
                            )
                            self.assertLess(position[1], 2)
                        else:
                            self.assertGreater(position[1], 35)
                        self.assertTrue(
                            page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                        )
                        self.assertTrue(
                            header.evaluate("""el => {
                            const boxes = Array.from(el.querySelectorAll("h1,a"), a=>a.getBoundingClientRect());
                            return boxes.every((a,i)=>a.width && a.height && boxes.slice(i+1).every(b=>
                              a.bottom<=b.top || b.bottom<=a.top || a.right<=b.left || b.right<=a.left));
                        }""")
                        )
                        if mode == "month":
                            self.assertTrue(header.get_by_text("Текущая неделя").is_visible())
                            self.assertTrue(header.get_by_text("Сегодня").is_visible())
                    if next_index is not None:
                        target = links.nth(next_index)
                        if width == 680:
                            target.focus()
                            target.press("Enter")
                        else:
                            target.click()
                        page.wait_for_url("**mode=" + ("month", "week", "day")[next_index] + "**")

    def test_calendar_revert_print_back_and_pet_switch(self):
        page = self.open_report()
        stale = page.locator("#report-stale")
        start = page.locator("#id_start_date_display")
        original = start.input_value()
        start.fill("31.02.2025")
        self.assertTrue(stale.is_visible())
        self.choose_format(page, "csv")
        self.assertTrue(start.evaluate("input => !input.validity.valid"))
        start.fill(original)
        self.assertTrue(stale.is_hidden())
        page.locator("#id_course").select_option(str(self.course.pk))
        self.assertTrue(stale.is_visible())
        page.locator("#id_course").select_option("")
        self.assertTrue(stale.is_hidden())
        start.fill(self.day.strftime("%d.%m.%Y"))
        page.locator("#id_end_date_display + button").click()
        if self.day.month != timezone.localdate().month:
            page.get_by_role("button", name="Предыдущий месяц").click()
        page.locator(f'[data-day="{self.day}"]').click()
        page.locator("#id_course").select_option(str(self.course.pk))
        page.emulate_media(media="print")
        self.assertTrue(page.locator(".journal").first.is_hidden())
        page.emulate_media(media="screen")
        page.locator("#report-print").click()
        self.check_preview(page)
        page.locator("#print:enabled").wait_for()
        printed = document_text("pdf", page.pdf(format="A4"))
        for word in ("Основной", "Альфа", "Утро", "Вечер"):
            self.assertIn(word, printed)
        for word in ("Бета", "Вчера", "Завтра", "Сформировать"):
            self.assertNotIn(word, printed)
        page.go_back()
        page.wait_for_function("""() => {
            const heading = document.querySelector('.report-heading').dataset;
            const data = new FormData(document.querySelector('#report-filters'));
            return document.querySelector('#report-stale').hidden === (
                heading.start === data.get('start_date') && heading.end === data.get('end_date')
                && heading.course === data.get('course'));
        }""")
        self.select_day(page)
        page.get_by_role("link", name="Туча").click()
        self.assertEqual(page.locator("#id_course").input_value(), "")
        self.assertEqual(page.locator("#id_start_date").input_value(), str(self.day))
        self.assertIn("Чужая запись", page.locator(".journal").inner_text())
        self.assertNotIn("Альфа", page.locator("main").inner_text())

    def test_no_javascript_download_and_print(self):
        page = self.open_report(javascript=False)
        page.locator("#id_start_date").fill(str(self.day + timedelta(days=3)))
        self.choose_format(page, "csv")
        self.assertIn("Проверьте даты", page.locator(".errorlist").inner_text())
        self.assertEqual(page.locator("#export, .report-heading").count(), 0)
        self.select_day(page, javascript=False)
        page.get_by_role("button", name="Сформировать").click()
        self.check_preview(page)
        page.goto(self.url)
        self.select_day(page, javascript=False)
        self.check_csv(self.download(page, "csv"))
        page.locator("#report-print").click()
        self.check_preview(page)

    def test_unavailable_course_never_downloads_all_courses(self):
        page = self.open_report()
        files = []
        page.on("download", files.append)
        self.select_day(page)
        page.locator("#id_course").evaluate("s => s.selectedOptions[0].value = '999999'")
        self.choose_format(page, "csv")
        page.locator("#export-status").wait_for()
        self.assertIn("Курс недоступен", page.locator("#export-status").inner_text())
        self.assertTrue(page.locator("#report-stale").is_visible())
        page.locator("#report-print").click()
        self.assertIn("Курс недоступен", page.locator(".errorlist").inner_text())
        self.assertEqual(page.locator("#print, #export, .report-heading, .journal").count(), 0)
        self.assertEqual(files, [])

    def test_edit_cancels_pending_preview_before_downloading(self):
        page = self.open_report()
        self.select_day(page)
        held = []
        page.route("**/report/?**", held.append, times=1)
        page.locator("#id_start_date_display").press("End")
        with page.expect_request("**/report/?**"):
            page.evaluate("() => document.querySelector('#report-filters').requestSubmit()")
        page.keyboard.press("Backspace")
        held[0].continue_()
        self.assertEqual(len(page.locator("#id_start_date_display").input_value()), 9)
        self.assertEqual(page.url, self.url)
        self.assertTrue(page.locator("#report-stale").is_visible())
        self.select_day(page)
        self.check_csv(self.download(page, "csv"))

    def test_late_file_after_edit_and_revert_is_discarded(self):
        page = self.open_report()
        files = []
        page.on("download", files.append)
        # Hold a real response after its body has arrived, when abort alone is too late.
        page.evaluate("""() => {
            const read = Response.prototype.blob;
            Response.prototype.blob = async function () {
                const blob = await read.call(this);
                await new Promise(resolve => window.releaseFile = resolve);
                return blob;
            };
        }""")
        self.choose_format(page, "csv")
        page.wait_for_function("() => !!window.releaseFile")
        page.locator("#id_course").select_option(str(self.course.pk))
        page.locator("#id_course").select_option("")
        self.assertIsNone(page.locator("#export").get_attribute("aria-busy"))
        page.evaluate("() => window.releaseFile()")
        self.assertEqual(page.locator("#export summary").inner_text(), "Скачать отчёт")
        self.assertEqual(files, [])
