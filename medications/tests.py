import json
from email.message import Message
from io import BytesIO, StringIO
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils.html import escape

from . import client
from .models import Medication, SyncRun
from .normalize import RegistryError, normalize
from .sync import synchronize


def record(**fields):
    return {
        "uuid": str(uuid4()),
        "id": str(uuid4()),
        "registryStatus": {"name": "Зарегистрировано / Внесено в реестр"},
        "startValidityDate": "16.12.2026",
        "updateDate": "17.12.2026 10:30:00",
        "seriesAndRegNumber": "Серия №42",
        "regCertNumberConcat": True,
        "product": {
            "name": "Учебный",
            "secondaryLayoutList": [],
            "form": "капли",
            "dosage": "значение выпуска",
            "animalSpeciesList": [{"animalSpecies": {"name": "кошки"}}],
            "activeSubstanceList": [{"activeSubstance": {"name": "Вещество"}}],
            "producerList": [{"name": "Завод"}],
            "pharmGroup": {"name": "Группа"},
            "prescriptionDrug": False,
            **fields,
        },
    }


def page(records, n=1):
    return {
        "pageNumber": n,
        "itemCount": len(records),
        "lastPageNumber": (len(records) + 14) // 15,
        "itemPerPage": 15,
        "itemList": records[(n - 1) * 15 : n * 15],
    }


def response(data):
    stream = BytesIO(data)
    stream.status = 200
    stream.headers = Message()
    stream.headers["Content-Type"] = "application/json;charset=utf-8"
    return stream


class ClientTests(SimpleTestCase):
    @patch("medications.client.time.sleep")
    @patch("medications.client.build_opener")
    def test_request_retries_and_payload(self, opener, sleep):
        data = page([record()])
        opener.return_value.open.side_effect = [
            HTTPError(client.URL, 429, "", {"Retry-After": "8"}, None),
            HTTPError(client.URL, 503, "", {}, None),
            response(json.dumps(data).encode()),
        ]
        self.assertEqual(client.fetch(1), data)
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, client.URL)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(
            json.loads(request.data)["pageDetails"], {"itemsPerPage": 15, "pageNumber": 1}
        )
        self.assertEqual(sleep.call_args_list, [call(8), call(4)])

    @patch("medications.client.time.sleep")
    @patch("medications.client.build_opener")
    def test_timeout_and_no_retry_on_forbidden_or_bad_json(self, opener, sleep):
        send = opener.return_value.open
        send.side_effect = TimeoutError()
        with self.assertRaises(RegistryError):
            client.fetch(2)
        self.assertEqual(send.call_count, 3)
        send.reset_mock()
        send.side_effect = [HTTPError(client.URL, 403, "", {}, None), response(b"{")]
        for error in ("403", "JSON"):
            with self.assertRaisesMessage(RegistryError, error):
                client.fetch(1)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(sleep.call_count, 2)

    def test_country_requires_matching_identifier(self):
        country = {"guid": "a", "name": "Страна"}
        entity = {"businessEntity": {"juridicalAddress": {"country": country}}}
        producer = {"name": "Завод", "address": {"businessEntity": entity}}
        data = record(producerList=[producer], originCountry={"guid": "b", "name": None})
        self.assertFalse(normalize(data).country)
        data["product"]["originCountry"]["guid"] = "a"
        self.assertEqual(normalize(data).country, "Страна")

    def test_mapping_and_uncertainty(self):
        data = record(instructionList=[{"file": {"name": "Файл", "ref": "javascript:bad()"}}])
        item = normalize(data)
        self.assertTrue(item.source_url.endswith(data["id"]))
        self.assertEqual(str(item.external_uuid), data["uuid"])
        self.assertEqual(item.number, "Серия №42")
        self.assertEqual(item.instructions, [{"name": "Файл", "date": "", "language": ""}])
        self.assertTrue(item.for_cat)
        self.assertIn("не указан", item.species_note("dog"))
        self.assertIn("Недостаточно", item.species_note("other"))
        item = normalize(
            {
                "uuid": str(uuid4()),
                "product": {
                    "name": "Другой",
                    "secondaryLayoutList": [],
                    "purpose": "для кошек",
                    "animalSpeciesList": [],
                },
            }
        )
        self.assertIn("Недостаточно", item.species_note("cat"))
        self.assertIsNone(item.prescription)
        self.assertIsNone(item.is_current)
        self.assertEqual(item.contraindications, "")
        self.assertEqual(item.side_effects, "")


class SyncTests(TestCase):
    def setUp(self):
        self.records = [record() for _ in range(16)]

    def load(self, **options):
        return synchronize(fetch=lambda n: page(self.records, n), delay=0, **options)

    def test_interactive_verification_rejects_changed_registration(self):
        from .sync import extend_catalog, registry_progress

        self.load(max_pages=2)
        item = Medication.objects.get(external_uuid=self.records[0]["uuid"])
        self.records[0]["registryStatus"]["name"] = "Приостановлена"
        self.records[0]["updateDate"] = "18.12.2026 10:30:00"
        with (
            patch("medications.client.fetch", return_value=page(self.records)),
            self.assertRaises(RegistryError),
        ):
            extend_catalog(registry_progress()["next"])
        self.assertEqual(registry_progress()["next"], 1)
        self.client.force_login(get_user_model().objects.create_user("reader"))
        self.assertContains(
            self.client.get(reverse("medication", args=[item.pk])), "Сверка не завершена"
        )
        self.load()
        item.refresh_from_db()
        self.assertEqual(item.status, "Приостановлена")

    def test_changed_status_on_second_pass(self):
        def fetch(number):
            if number == 2:
                self.records[0]["registryStatus"]["name"] = "Отменена"
            return page(self.records, number)

        with self.assertRaises(RegistryError):
            synchronize(fetch=fetch, delay=0)
        self.assertFalse(Medication.objects.exists())

    def test_invalid_layout_keeps_old_data(self):
        product = self.records[0]["product"]
        product["secondaryLayoutList"] = [{"file": {"id": str(uuid4()), "name": "a.png"}}]
        self.load()
        item = Medication.objects.get(external_uuid=self.records[0]["uuid"])
        for bad in (None, {}, "a", [None], [{}], [{"file": {}}]):
            product["secondaryLayoutList"] = bad
            with self.assertRaises(RegistryError):
                self.load()
            item.refresh_from_db()
            self.assertTrue(item.layouts)
        product["secondaryLayoutList"] = []
        self.load()
        item.refresh_from_db()
        self.assertFalse(item.layouts)

    def test_multiple_pages_preview_repeat_and_update(self):
        self.assertEqual(self.load(dry_run=True).created, 16)
        self.assertFalse(Medication.objects.exists())
        self.assertEqual(self.load(max_pages=1).created, 15)
        self.assertEqual(self.load().created, 1)
        self.assertEqual(self.load().unchanged, 16)
        first = Medication.objects.get(external_uuid=self.records[0]["uuid"])
        self.records[0]["product"]["name"] = "Переименование"
        self.records[0]["registryStatus"]["name"] = "Регистрация отменена"
        self.assertEqual(self.load().updated, 1)
        first.refresh_from_db()
        self.assertEqual(first.name, "Переименование")
        self.assertFalse(first.is_current)
        self.assertTrue(first.warning)
        self.records = self.records[:1]
        self.load()
        self.assertEqual(Medication.objects.count(), 16)
        self.assertEqual(Medication.objects.filter(missing=True).count(), 15)

    def test_only_a_complete_reconciliation_flags_missing_registry_ids(self):
        from django.utils import timezone

        from pets.models import Pet

        a, b, c = record(), record(), record()
        self.records = [a, b]
        self.load()
        item = Medication.objects.get(external_uuid=a["uuid"])
        local = Medication.objects.create(
            external_uuid=uuid4(), from_registry=False, name=item.name, is_current=True
        )
        pet = Pet.objects.create(
            owner=get_user_model().objects.create_user("reader"), name="Луна", species="cat"
        )
        day = timezone.localdate()
        course = pet.courses.create(title="Курс", start_date=day, end_date=day)
        rx = course.prescriptions.create(
            medication=item, medicine_name=item.name, dose_text="1", start_date=day, end_date=day
        )
        self.records = [b, c]
        self.load(dry_run=True)
        self.load(max_pages=1)
        item.refresh_from_db()
        self.assertTrue(item.is_current)
        self.load()
        self.load()
        item.refresh_from_db()
        self.assertIsNone(item.is_current)
        self.assertIn("Перепроверьте", item.warning)
        local.refresh_from_db()
        self.assertTrue(local.is_current)
        self.assertEqual(Medication.objects.filter(missing=True).count(), 1)
        rx.refresh_from_db()
        self.assertEqual(rx.medication_id, item.pk)
        self.records.append(a)
        self.load()
        item.refresh_from_db()
        self.assertTrue(item.is_current)
        self.assertFalse(item.warning)

    def test_invalid_page_and_duplicate_abort_without_changes(self):
        self.load()
        previous = list(Medication.objects.values_list("name", "synced_at"))
        self.records[0]["product"]["name"] = "Не сохранять"
        for bad in (
            None,
            {},
            page(self.records),
            page([*self.records[:15], self.records[0]], 2),
            page([*self.records[:15], record(prescriptionDrug="нет")], 2),
        ):
            with self.subTest(bad=type(bad)), self.assertRaises(RegistryError):
                synchronize(fetch=Mock(side_effect=[page(self.records), bad]), delay=0)
            self.assertTrue(SyncRun.objects.first().error)
            self.assertEqual(previous, list(Medication.objects.values_list("name", "synced_at")))

    @patch("medications.sync.client.fetch")
    def test_command_dry_run_and_lock(self, fetch):
        fetch.return_value = page(self.records)
        out = StringIO()
        call_command("sync_medications", "--dry-run", "--max-pages", "1", stdout=out)
        self.assertIn("новых 15", out.getvalue())
        self.assertEqual(fetch.call_count, 1)
        SyncRun.objects.create()
        with self.assertRaisesMessage(CommandError, "уже выполняется"):
            call_command("sync_medications")
        self.assertEqual(fetch.call_count, 1)

    def test_partial_run_visible_and_older_update_rejected(self):
        self.load(max_pages=1)
        self.client.force_login(get_user_model().objects.create_user("test"))
        self.assertContains(self.client.get(reverse("medications")), "15 из 16")
        self.records[0]["updateDate"] = "01.01.2020 10:00:00"
        with self.assertRaises(RegistryError):
            self.load()
        self.assertEqual(Medication.objects.count(), 15)

    def test_atomic_save_on_database_failure(self):
        self.load(max_pages=1)
        self.records[0]["product"]["name"] = "Новое"
        with (
            patch("medications.sync.Medication.objects.bulk_update", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.load()
        self.assertEqual(Medication.objects.count(), 15)
        self.assertFalse(Medication.objects.filter(name="Новое").exists())


class CatalogTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("reader")
        self.client.force_login(self.user)
        self.url = reverse("medications")

    def test_empty_and_login(self):
        self.assertContains(self.client.get(self.url), "Каталог пока пуст")
        self.client.logout()
        for url in (self.url, reverse("medication_search"), reverse("medication", args=[1])):
            self.assertEqual(self.client.get(url).status_code, 302)

    def test_filters_pagination_and_suggestions(self):
        Medication.objects.bulk_create([normalize(record()) for _ in range(17)])
        normalize(record(name="Другое", animalSpeciesList=[], prescriptionDrug=True)).save()
        args = {
            "species": "cat",
            "form": "капли",
            "group": "Группа",
            "prescription": "no",
            "q": "ВЕЩЕСТВО",
        }
        result = self.client.get(self.url, args)
        self.assertEqual(result.context["page"].paginator.count, 17)
        self.assertContains(result, 'class="med-card"', count=16)
        self.assertNotContains(result, "Далее")
        self.assertContains(result, 'data-next="2"')
        self.assertContains(result, 'id="med-more"')
        second = self.client.get(self.url, {**args, "page": 2})
        self.assertEqual(len(second.context["page"]), 1)
        self.assertContains(second, 'data-next=""')
        self.assertNotContains(second, 'page=2"')
        first_ids = {item.pk for item in result.context["page"]}
        self.assertNotIn(second.context["page"][0].pk, first_ids)
        for key, value in (("species", "dog"), ("q", "Нет такого"), ("prescription", "yes")):
            self.assertContains(
                self.client.get(self.url, {**args, key: value}), "Ничего не найдено"
            )
        url = reverse("medication_search")
        self.assertEqual(len(self.client.get(url, {"q": "учеб"}).json()["results"]), 8)
        params = {"species": "cat", "q": "другое"}
        self.assertEqual(self.client.get(url, params).json()["results"], [])
        result = self.client.get(url, {**params, "all": 1}).json()["results"]
        self.assertIn("Недостаточно", result[0]["note"])

    def test_catalog_reset_links_keep_only_the_search_query(self):
        normalize(record()).save()
        search = {"q": "Нет & такого"}
        params = {**search, "species": "cat", "form": "капли", "page": 2}
        reset = f'data-med-reset href="?{urlencode(search)}"'
        page = self.client.get(self.url, params)
        self.assertContains(page, reset, count=2)
        self.assertContains(page, "Сбросить все фильтры")
        headers = {"X-Requested-With": "XMLHttpRequest"}
        self.assertContains(self.client.get(self.url, params, headers=headers), reset)
        self.assertNotContains(self.client.get(self.url, search, headers=headers), "data-med-reset")

    def test_live_results_keep_filters_and_hide_producer(self):
        item = normalize(record(name="Капли <пример>"))
        item.is_current = False
        item.save()
        normalize(record(name="Другой")).save()
        headers = {"X-Requested-With": "XMLHttpRequest"}
        response = self.client.get(self.url, {"q": "Капли", "species": "cat"}, headers=headers)
        self.assertTemplateUsed(response, "medications/results.html")
        self.assertTemplateNotUsed(response, "base.html")
        self.assertIn("X-Requested-With", response.headers["Vary"])
        self.assertContains(response, 'data-count="1"')
        self.assertContains(response, "Капли &lt;пример&gt;")
        self.assertContains(response, item.warning)
        self.assertNotContains(response, item.producer)
        self.assertNotContains(response, "Другой")
        detail = reverse("medication", args=[item.pk])
        query = response.wsgi_request.GET.urlencode()
        self.assertContains(response, f"{detail}?{escape(query)}")
        details = self.client.get(f"{detail}?{query}")
        self.assertContains(details, item.producer)
        self.assertContains(details, f"{self.url}?{escape(query)}")
        empty = self.client.get(self.url, {"species": "dog"}, headers=headers)
        self.assertContains(empty, 'data-count="0"')
        self.assertContains(empty, "Ничего не найдено")

    def test_untrusted_text_and_read_only_admin(self):
        item = normalize(
            record(
                sideEffect="<script>alert(1)</script>",
                instructionList=[{"file": {"ref": "javascript:bad()"}}],
            )
        )
        item.save()
        result = self.client.get(reverse("medication", args=[item.pk]))
        self.assertContains(result, "&lt;script&gt;alert(1)&lt;/script&gt;")
        self.assertNotContains(result, "javascript:bad")
        self.assertContains(result, "Нет сведений")
        self.client.force_login(get_user_model().objects.create_superuser("staff"))
        url = reverse("admin:medications_medication_changelist")
        self.assertContains(self.client.get(url, {"q": "учеб", "animal": "кошки"}), item.name)
        edit = reverse("admin:medications_medication_change", args=[item.pk])
        self.assertEqual(self.client.post(edit, {"name": "x"}).status_code, 403)
