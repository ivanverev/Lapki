from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Medication


@override_settings(MEDICATION_AUTO_CATALOG=False, MEDICATION_AUTO_PHOTOS=False)
class CatalogFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.reader = get_user_model().objects.create_user("reader")
        for name, species, form, group, prescription in (
            ("А", ["кошка"], "таблетки", "Первая", False),
            ("Б", ["кошки"], "капли", "Вторая", None),
            ("В", ["собаки"], "таблетки", "Вторая", True),
            ("Г", ["кошки", "собака"], "таблетки", "Первая", True),
            ("Д", ["грызуны"], "брикет-приманка", "Третья", None),
        ):
            Medication.objects.create(
                external_uuid=uuid4(),
                name=name,
                species=species,
                form=form,
                group=group,
                prescription=prescription,
                substances="Вещество" if name in ("Б", "В") else "",
            )

    def setUp(self):
        self.client.force_login(self.reader)
        self.url = reverse("medications")

    def check_results(self, names, *, partial=True, **params):
        headers = {"X-Requested-With": "XMLHttpRequest"} if partial else {}
        response = self.client.get(self.url, params, headers=headers)
        self.assertContains(response, f'data-count="{len(names)}"')
        self.assertEqual([item.name for item in response.context["page"]], list(names))
        if partial:
            self.assertContains(response, '<template id="med-options">')
        filters = response.context["filters"]
        self.assertTrue(filters.is_valid(), filters.errors)
        options = {}
        for key in ("species", "form", "group", "prescription"):
            self.assertContains(response, str(filters[key]), html=True)
            choices = dict(filters.fields[key].choices)
            self.assertIn("", choices)
            options[key] = set(choices) - {""}
        return options

    def test_species_then_form_and_resets(self):
        initial = self.check_results("АБВГД", partial=False)
        self.assertEqual(initial["species"], {"cat", "dog", "грызуны"})
        self.assertIn("брикет-приманка", initial["form"])
        cats = self.check_results("АБГ", species="cat")
        self.assertEqual(cats["form"], {"таблетки", "капли"})
        self.assertEqual(cats["species"], initial["species"])
        both = self.check_results("АГ", species="cat", form="таблетки")
        self.assertEqual(both["form"], cats["form"])
        self.assertEqual(both["species"], {"cat", "dog"})
        self.assertEqual(both["group"], {"Первая"})
        self.assertEqual(both["prescription"], {"yes", "no"})
        tablets = self.check_results("АВГ", form="таблетки")
        self.assertEqual(tablets["group"], {"Первая", "Вторая"})
        self.assertEqual(tablets["form"], initial["form"])
        self.assertEqual(self.check_results("АБВГД"), initial)

    def test_reverse_order_and_replacing_a_selection(self):
        bait = self.check_results("Д", form="брикет-приманка", partial=False)
        self.assertEqual(bait["species"], {"грызуны"})
        self.assertEqual(bait["prescription"], {"unknown"})
        unknown = self.check_results("БД", prescription="unknown")
        self.assertEqual(unknown["form"], {"капли", "брикет-приманка"})
        second = self.check_results("БВ", group="Вторая")
        self.assertEqual(second["prescription"], {"yes", "unknown"})
        params = {"species": "dog", "form": "таблетки", "prescription": "yes"}
        first = self.check_results("Г", **params, group="Первая")
        self.assertEqual(first["group"], {"Первая", "Вторая"})
        self.assertEqual(first["species"], {"cat", "dog"})
        self.assertEqual(self.check_results("В", **params, group="Вторая")["species"], {"dog"})

    def test_search_narrows_choices_and_keeps_a_resettable_selection_on_no_match(self):
        result = self.check_results("Б", q="ВЕЩЕСТВО", species="cat")
        self.assertEqual(result["species"], {"cat", "dog"})
        self.assertEqual(result["form"], {"капли"})
        self.assertEqual(result["prescription"], {"unknown"})
        response = self.client.get(self.url, {"q": "нет такого", "species": "cat"})
        self.assertContains(response, 'data-count="0"')
        self.assertContains(
            response, '<option value="cat" selected hidden>Кошки</option>', html=True
        )
        self.assertNotContains(response, 'value="таблетки"')
