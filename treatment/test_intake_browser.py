import os
from datetime import timedelta
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from django.utils import timezone

from pets.models import Pet

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@skipUnless(sync_playwright, "Requires Playwright and Chromium")
class IntakeBrowserTests(StaticLiveServerTestCase):
    def test_only_confirmed_online_forms_can_submit(self):
        owner = get_user_model().objects.create_user("reader")
        pet = Pet.objects.create(owner=owner, name="Луна", species="cat")
        now = timezone.now()
        day = timezone.localdate(now)
        course = pet.courses.create(title="Курс", start_date=day, end_date=day)
        rx = course.prescriptions.create(
            medicine_name="Тест",
            dose_text="1",
            start_date=day,
            end_date=day,
            published_at=now - timedelta(hours=1),
        )
        row = rx.intakes.create(planned_at=now - timedelta(minutes=1))
        self.client.force_login(owner)
        key = settings.SESSION_COOKIE_NAME
        cookie = {"name": key, "value": self.client.cookies[key].value, "url": self.live_server_url}
        url = self.live_server_url + reverse("intake", args=[row.pk])
        with (
            sync_playwright() as pw,
            pw.chromium.launch(channel=os.getenv("PLAYWRIGHT_CHROMIUM_CHANNEL")) as browser,
        ):
            for enabled in (False, True):
                blocked = browser.new_context(java_script_enabled=enabled)
                blocked.add_cookies([cookie])
                tab = blocked.new_page()
                tab.route("**/intake.js*", lambda route: route.fulfill(status=404))
                tab.goto(url)
                expect(tab.locator("#intake-message a")).to_be_visible()
                expect(tab.locator("[data-save]").first).to_be_disabled()
                blocked.close()
            context = browser.new_context()
            context.add_cookies([cookie])
            page = context.new_page()
            posts = []
            page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
            held = []
            page.route("**/state/**", lambda route: held.append(route), times=1)
            page.goto(url, wait_until="domcontentloaded")
            button = page.locator("#intake-card [data-save]").first
            expect(button).to_be_disabled()
            context.set_offline(True)
            expect(page.locator("#intake-retry")).to_be_visible()
            page.evaluate(
                "window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}))"
            )
            expect(button).to_be_disabled()
            button.evaluate("b => {b.click(); b.form.requestSubmit()}")
            page.keyboard.press("Enter")
            context.set_offline(False)
            expect(button).to_be_enabled()
            page.goto(self.live_server_url)
            page.go_back()
            expect(button).to_be_enabled()
            self.assertEqual(posts, [])
            button.click()
            expect(page.locator(".event .badge-state").first).to_contain_text("Выполнен")
            self.assertEqual(len(posts), 1)
