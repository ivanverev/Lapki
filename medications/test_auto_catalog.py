from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import client
from .models import Medication, SyncRun
from .normalize import RegistryError
from .sync import registry_progress, synchronize
from .tests import page, record


@override_settings(MEDICATION_AUTO_CATALOG=True, MEDICATION_AUTO_PHOTOS=True)
class AutomaticCatalogTests(TestCase):
    def setUp(self):
        self.catalog = reverse("medications")
        self.user = get_user_model().objects.create_user("reader")
        self.client.force_login(self.user)
        self.records = [record(name=f"Я{i}") for i in range(15)]
        self.records += [record(name=f"А{i}", form="сироп") for i in range(17)]
        self.fetch = self.enterContext(
            patch.object(client, "fetch", side_effect=lambda n, **kwargs: page(self.records, n))
        )

    def endpoint(self, n):
        return reverse("medication_load_page", args=[n])

    def test_only_authenticated_csrf_post_can_extend_the_catalog(self):
        url = self.endpoint(1)
        self.assertContains(self.client.get(self.catalog), f'data-extend="{url}"')
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(Client().post(url).status_code, 302)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        self.assertEqual(strict.post(url).status_code, 403)
        self.client.post(self.endpoint(3))
        self.fetch.assert_not_called()
        self.assertFalse(SyncRun.objects.exists())

    def test_first_visit_resume_stale_tab_and_finish(self):
        first = self.client.post(self.endpoint(1))
        self.assertContains(first, 'class="med-card"', count=15)
        self.assertContains(first, "15 из 32")
        self.assertContains(first, "data-lookup=")
        self.assertNotContains(first, 'value="сироп"')
        self.assertContains(self.client.get(self.catalog), self.endpoint(2))
        self.client.post(self.endpoint(1))
        self.fetch.assert_called_once_with(1, interactive=True)
        second = self.client.post(self.endpoint(2) + "?page=2")
        self.assertContains(second, 'value="сироп"')
        self.assertContains(second, "30 из 32")
        self.assertContains(second, 'class="med-card"', count=15)
        self.assertNotContains(second, "Я0")
        final = self.client.post(self.endpoint(3) + "?page=3")
        self.assertContains(final, 'class="med-card"', count=2)
        self.assertContains(final, "А16")
        self.assertContains(final, "Продолжите сверку")
        for step in (4, 5, 6):
            final = self.client.post(self.endpoint(step))
        self.assertNotContains(final, "data-extend=")
        self.assertNotContains(self.client.get(self.catalog), "data-extend=")
        self.client.post(self.endpoint(4))
        self.assertEqual(self.fetch.call_count, 8)
        self.assertEqual(Medication.objects.count(), 32)

    def test_filtering_does_not_trigger_a_registry_scan(self):
        self.client.post(self.endpoint(1))
        result = self.client.get(self.catalog, {"q": "А14"})
        self.assertContains(result, "Среди загруженных")
        self.assertContains(result, self.endpoint(2))
        self.assertEqual(self.fetch.call_count, 1)
        filtered = self.client.post(self.endpoint(2), query_params={"q": "А14"})
        self.assertContains(filtered, 'class="med-card"', count=1)
        self.assertContains(filtered, "А14")
        self.assertContains(filtered, 'value="сироп"')
        self.assertNotContains(filtered, 'value="капли"')
        self.assertContains(filtered, '<option value="no">Без рецепта</option>', html=True)
        self.assertNotContains(filtered, 'value="unknown"')
        self.assertEqual(Medication.objects.count(), 30)

    def test_release_is_visible_before_a_namesake_arrives_in_a_later_batch(self):
        for i, number in ((0, "Р-101"), (15, "Р-102")):
            self.records[i] = record(name="Пример", form="гель", dosage="5%")
            self.records[i]["seriesAndRegNumber"] = number
        first = self.client.post(self.endpoint(1))
        self.assertContains(first, "Дозировка выпуска — 5%")
        self.assertContains(first, "Рег. номер Р-101")
        self.assertNotContains(first, "Р-102")
        second = self.client.post(self.endpoint(2), query_params={"page": 2})
        self.assertContains(second, "Рег. номер Р-102")
        self.assertNotContains(second, "Р-101")

    def test_failed_or_repeated_page_preserves_previous_progress(self):
        self.client.post(self.endpoint(1))
        repeated = page([*self.records[:15], *self.records[:15], *self.records[30:]], 2)
        self.fetch.side_effect = [
            RegistryError("offline"),
            page(self.records),
            repeated,
            page(self.records),
            page(self.records, 2),
        ]
        for _ in range(2):
            self.assertEqual(self.client.post(self.endpoint(2)).status_code, 503)
            self.assertEqual(Medication.objects.count(), 15)
            self.assertEqual(registry_progress()["next"], 2)
        self.assertContains(self.client.post(self.endpoint(2)), "30 из 32")

    def test_partial_import_resumes_without_counting_local_cards_or_previews(self):
        Medication.objects.create(
            name="Местный", from_registry=False, external_uuid=record()["uuid"]
        )
        synchronize(max_pages=1)
        synchronize(dry_run=True, delay=0)
        self.assertEqual(registry_progress(), {"next": 2, "count": 15, "total": 32})
        self.client.post(self.endpoint(2))
        synchronize(max_pages=1)
        self.assertEqual(registry_progress()["next"], 3)
        self.assertEqual(Medication.objects.count(), 31)

    def test_one_duplicate_cannot_complete_a_thirty_record_catalog(self):
        self.records = self.records[:30]
        self.client.post(self.endpoint(1))
        self.records[15] = self.records[14]
        self.assertEqual(self.client.post(self.endpoint(2)).status_code, 503)
        self.assertEqual(registry_progress(), {"next": 2, "count": 15, "total": 30})
        self.records[15] = record()
        self.client.post(self.endpoint(2))
        self.assertTrue(registry_progress()["checking"])
        for step in (3, 4):
            self.client.post(self.endpoint(step))
        self.assertEqual(registry_progress(), {"next": None, "count": 30, "total": 30})

    def test_replaced_first_page_requires_an_ordered_second_pass(self):
        def status():
            out = StringIO()
            call_command("family_status", stdout=out)
            return out.getvalue()

        self.records.extend(record() for _ in range(13))
        for step in (1, 2):
            self.client.post(self.endpoint(step))
        old = self.records[0]
        self.records[0] = record()
        self.assertContains(self.client.post(self.endpoint(3)), "Полнота каталога не подтверждена")
        self.assertIn("полнота не подтверждена", status())
        self.assertEqual(self.client.post(self.endpoint(4)).status_code, 503)
        self.assertEqual(registry_progress()["next"], 1)
        self.assertNotIn("Каталог · сверен", status())
        for step in range(1, 7):
            self.assertNotIn("Каталог · сверен", status())
            self.assertEqual(self.client.post(self.endpoint(step)).status_code, 200)
        self.assertIn("Каталог · сверен", status())
        self.assertIsNone(registry_progress()["next"])
        for row in (old, self.records[0]):
            self.assertTrue(
                Medication.objects.filter(external_uuid=row["uuid"], missing=False).exists()
            )

    def test_changed_prefix_restarts_without_deleting_cards(self):
        for change in ("insert", "delete", "swap"):
            self.client.post(self.endpoint(1))
            if change == "insert":
                self.records.insert(0, record())
            elif change == "delete":
                self.records.pop()
            else:
                self.records[14], self.records[15] = self.records[15], self.records[14]
            self.assertEqual(self.client.post(self.endpoint(2)).status_code, 503)
            self.assertEqual(registry_progress()["next"], 1)
            self.assertGreaterEqual(Medication.objects.count(), 15)
            self.assertFalse(Medication.objects.filter(missing=True).exists())

    def test_concurrent_continuation_during_fetch_is_rejected(self):
        self.client.post(self.endpoint(1))

        def overlapping(number, **kwargs):
            self.assertEqual(self.client.post(self.endpoint(2)).status_code, 503)
            return page(self.records, number)

        self.fetch.side_effect = overlapping
        self.assertEqual(self.client.post(self.endpoint(2)).status_code, 200)
        self.assertEqual(registry_progress()["count"], 30)

    def test_expired_web_lock_and_active_import(self):
        lock = SyncRun.objects.create(registry_page=1)
        self.assertEqual(self.client.post(self.endpoint(1)).status_code, 503)
        self.fetch.assert_not_called()
        SyncRun.objects.filter(pk=lock.pk).update(started=timezone.now() - timedelta(minutes=3))
        self.assertContains(self.client.post(self.endpoint(1)), "15 из 32")
        lock.refresh_from_db()
        self.assertTrue(lock.error)

    @override_settings(MEDICATION_AUTO_CATALOG=False)
    def test_disabled_on_offline_hosts(self):
        self.assertNotContains(self.client.get(self.catalog), "data-extend=")
        self.assertEqual(self.client.post(self.endpoint(1)).status_code, 404)
        self.fetch.assert_not_called()
