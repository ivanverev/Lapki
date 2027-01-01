from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from lxml import html

from .models import Medication
from .variants import other_releases


class ReleaseTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user("reader"))

    def card(self, name, form, strength="", **fields):
        return Medication.objects.create(
            external_uuid=uuid4(), name=name, form=form, strength=strength, **fields
        )

    @override_settings(MEDICATION_AUTO_CATALOG=False)
    def test_tiles_keep_registration_across_pages_and_filters_without_extra_queries(self):
        for i in range(15):
            self.card(f"А{i}", "капли")
        first = self.card("Пример", "гель", "5%", number="Р-101", species=["кошки"])
        second = self.card("Пример", "гель", "5%", number="Р-102", species=["собаки"])
        url = reverse("medications")
        headers = {"X-Requested-With": "XMLHttpRequest"}
        with CaptureQueriesContext(connection) as queries:
            page = self.client.get(url, headers=headers)
        with self.assertNumQueries(len(queries)):
            more = self.client.get(url, {"page": 2}, headers=headers)
        filtered = self.client.get(url, {"species": "cat"})
        for response, item, other in (
            (page, first, second),
            (more, second, first),
            (filtered, first, second),
        ):
            doc = html.fromstring(response.content.decode())
            (tile,) = doc.xpath(f'//a[@data-id="{item.pk}"]')
            self.assertTrue(tile.get("href").startswith(reverse("medication", args=[item.pk])))
            self.assertEqual(
                tile.xpath('.//small[@class="med-attribute"]/text()'),
                ["гель", "Дозировка выпуска — 5%", f"Рег. номер {item.number}"],
            )
            self.assertNotContains(response, other.number)

    def test_tiles_omit_missing_fields_and_use_packaging_for_shared_numbers(self):
        self.card("Пример", "  ", " ##### ", package="5 мл", producer="Фабрика")
        self.card("Пример", "", package="10 мл")
        self.card("Второй", "мазь", number="Р-5", package="20 г")
        self.card("Второй", "мазь", number="Р-5", package="40 г")
        self.card("Без сведений", "")
        response = self.client.get(reverse("medications"))
        tiles = html.fromstring(response.content.decode()).xpath('//a[@class="med-card"]')
        self.assertEqual(
            [tile.xpath('.//small[@class="med-attribute"]/text()') for tile in tiles],
            [
                [],
                ["мазь", "Рег. номер Р-5", "20 г"],
                ["мазь", "Рег. номер Р-5", "40 г"],
                ["5 мл", "Фабрика"],
                ["10 мл"],
            ],
        )
        results = self.client.get(reverse("medication_search"), {"q": "Пример"}).json()["results"]
        self.assertEqual(results[0]["info"], "5 мл · Фабрика · Отпуск не указан")
        results = self.client.get(reverse("medication_search"), {"q": "Второй"}).json()["results"]
        self.assertIn("20 г", results[0]["info"])
        self.assertIn("40 г", results[1]["info"])

    def test_all_release_pages_and_exact_dose(self):
        cards = [
            self.card("Пример", "гель", f"{i} мг", number=f"Р-{i}", package=f"{i} мл")
            for i in range(5, 16)
        ]
        url = reverse("medication_search")
        first = self.client.get(url, {"q": "пример"}).json()
        self.assertEqual((first["count"], first["next"]), (11, 2))
        last = self.client.get(url, {"q": "пример", "page": 2}).json()
        self.assertIsNone(last["next"])
        self.assertEqual(
            [x["id"] for x in first["results"] + last["results"]], [c.pk for c in cards]
        )
        for q in ("5мг", "5  МЛ", "р-5", "Пример 5 мг"):
            rows = self.client.get(url, {"q": q}).json()["results"]
            self.assertEqual([r["id"] for r in rows], [cards[0].pk])
            self.assertIn("5 мл", rows[0]["info"])

    def test_detail_accepts_label_value_pairs_without_variant_metadata(self):
        item = self.card("Пример", "гель", "5%")
        response = self.client.get(reverse("medication", args=[item.pk]))
        blocks = response.context["blocks"]
        self.assertIn(("Дозировка выпуска", "5%"), blocks[0][1])
        html = render_to_string(
            "medications/detail.html",
            {"item": item, "blocks": blocks},
            request=response.wsgi_request,
        )
        self.assertInHTML("<dd>5%</dd>", html)
        self.assertInHTML("<dd>гель</dd>", html)
        self.assertNotIn("Другие формы и дозировки", html)

    def test_links_in_every_direction_keep_filters_and_skip_the_current_card(self):
        cards = [
            self.card("Пример® сироп", "сироп", "2 мг/мл"),
            self.card("ПРИМЕР-гель", "гель", "5%"),
            self.card("Мазь Пример", "мазь", "10%"),
            self.card("Пример", "таблетки", "10 мг"),
            self.card("Пример", "таблетки", "2 мг"),
        ]
        for current in cards:
            response = self.client.get(
                reverse("medication", args=[current.pk]), {"q": "test", "form": "gel"}
            )
            self.assertContains(response, "Другие формы и дозировки")
            self.assertCountEqual(response.context["variants"], set(cards) - {current})
            for other in cards:
                url = reverse("medication", args=[other.pk])
                self.assertContains(
                    response, f'href="{url}?q=test&amp;form=gel"', count=int(other != current)
                )
        with self.assertNumQueries(1):
            variants = other_releases(cards[0])
            self.assertEqual(
                [v.release_label for v in variants[-2:]], ["таблетки · 2 мг", "таблетки · 10 мг"]
            )

    def test_different_products_and_duplicate_releases_are_excluded(self):
        details = {"producer": "ООО Завод", "substances": "Вещество"}
        item = self.card("Линия", "таблетки", "10 мг", **details)
        self.card("Линия", "Таблетки", "10мг", **details)
        self.card("Линия Форте", "мазь", **details)
        self.card("Линия+", "мазь", **details)
        self.card("Линия для кошек", "капли", **details)
        self.card("Другая линия", "гель", **details)
        self.card("Линия", "гель", producer="Фабрика", substances="Вещество")
        self.card("Линия", "мазь", producer="Завод", substances="Другой состав")
        self.card("Линия", "", "#####", **details)
        response = self.client.get(reverse("medication", args=[item.pk]))
        self.assertNotContains(response, "Другие формы и дозировки")
        self.card("Линия", "гель", "2%", is_current=False, **details)
        gel = self.card(
            "Линия®-гель",
            "гель",
            "2%",
            producer='Общество с ограниченной ответственностью "ЗАВОД"',
            is_current=True,
        )
        self.assertEqual(other_releases(item), [gel])

    def test_same_form_and_strength_keep_distinct_registrations_and_packages(self):
        item = self.card("Пример", "гель", "5%", number="Р-1", package="10 г")
        second = self.card("Пример", "гель", "5%", number="Р-2", package="10 г")
        third = self.card("Пример", "гель", "5%", number="Р-1", package="20 г")
        response = self.client.get(reverse("medication", args=[item.pk]))
        self.assertCountEqual(response.context["variants"], [second, third])
        self.assertContains(response, "Рег. номер Р-2")
        self.assertContains(response, "20 г")

    def test_strengths_in_titles_and_registration_warnings(self):
        item = self.card("Пример® 5% раствор для инъекций", "раствор для инъекций")
        other = self.card("Пример 10%", "раствор для инъекций", is_current=False)
        response = self.client.get(reverse("medication", args=[item.pk]))
        self.assertEqual(response.context["variants"], [other])
        self.assertContains(response, other.warning)
        self.assertEqual(other_releases(other), [item])

    def test_letter_codes_are_specific_to_the_trade_name(self):
        syrup = self.card("Гельминтал сироп", "суспензия")
        tablets = self.card("Гельминтал Т", "таблетки")
        self.card("Гельминтал Мини Табс", "таблетки")
        self.assertEqual(other_releases(syrup), [tablets])
        self.assertEqual(other_releases(tablets), [syrup])
        first = self.card("Витамин А", "капли")
        self.card("Витамин Е", "капсулы")
        self.assertEqual(other_releases(first), [])

    def test_single_card_keeps_decimal_commas_and_combined_strengths_intact(self):
        item = self.card("Пример", "таблетки", "0,75 мг; 3 мг; 7,5 мг", substances="Одно")
        url = reverse("medication", args=[item.pk])
        response = self.client.get(url)
        self.assertContains(response, '<span class="med-tag">0,75 мг</span>', html=True)
        self.assertNotContains(response, "Другие формы и дозировки")
        item.substances = "Одно; Другое"
        item.save()
        response = self.client.get(url)
        self.assertNotContains(response, "med-strengths")
        self.assertContains(response, item.strength)
