from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .forms import ObservationForm
from .views import save_observation


def form_data(form):
    return {field.name: field.field.widget.format_value(field.value()) or "" for field in form}


def edit_data(client, url):
    return form_data(client.get(url).context["form"])


class ObservationRevisionTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner")
        self.author = get_user_model().objects.create_user("member")
        self.pet = self.owner.pets.create(name="Луна", species="cat")
        self.pet.access.create(user=self.author)
        self.client.force_login(self.author)
        self.at = timezone.localtime().replace(second=0, microsecond=0) - timedelta(days=1)
        self.entry = self.pet.observations.create(
            author=self.author, observed_at=self.at, weight_kg=Decimal("4.1"), note="После еды"
        )
        self.url = reverse("edit_observation", args=[self.pet.pk, self.entry.pk])

    def test_stale_comment_does_not_restore_old_weight(self):
        first = edit_data(self.client, self.url)
        second = edit_data(self.client, self.url)
        first["weight_kg"] = "4,325"
        second["note"] = "После прогулки"
        self.assertEqual(self.client.post(self.url, first).status_code, 302)
        conflict = self.client.post(self.url, second)
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.weight_kg, self.entry.note), (Decimal("4.325"), "После еды"))
        self.assertContains(conflict, "Наблюдение уже изменилось")
        self.assertContains(conflict, "4,325")
        self.assertContains(conflict, "После прогулки")
        self.assertNotIn("submission_id", second)
        self.assertEqual(conflict.context["form"]["revision"].value(), second["revision"])
        self.assertEqual({d["key"] for d in conflict.context["differences"]}, {"weight_kg", "note"})
        self.assertContains(self.client.get(reverse("pet", args=[self.pet.pk])), "4,325 кг")
        for view in ("diary", "report", "print_report"):
            page = self.client.get(reverse(view, args=[self.pet.pk]))
            self.assertContains(page, "После еды")
            self.assertNotContains(page, "После прогулки")
            self.assertEqual(page.context["charts"]["weight"][0]["y"], [4.325])

        review = {**second, "review": conflict.context["review"], "transfer": "note"}
        draft = self.client.post(self.url, review)
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.revision, self.entry.note), (2, "После еды"))
        data = form_data(draft.context["form"])
        self.assertNotEqual(data["revision"], second["revision"])
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.weight_kg, Decimal("4.325"))
        self.assertEqual((self.entry.revision, self.entry.note), (3, second["note"]))

    def test_same_field_and_replayed_post_cannot_overwrite_a_newer_edit(self):
        data = edit_data(self.client, self.url)
        first = {**data, "weight_kg": "5,2"}
        self.assertEqual(self.client.post(self.url, first).status_code, 302)
        self.assertContains(self.client.post(self.url, first), "Все значения совпадают")
        conflict = self.client.post(self.url, {**data, "weight_kg": "3,2"})
        self.assertContains(conflict, "Наблюдение уже изменилось")
        self.assertEqual(conflict.context["form"]["weight_kg"].value(), "3,2")
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.revision, self.entry.weight_kg), (2, Decimal("5.2")))
        self.assertEqual(self.pet.observations.count(), 1)

    def test_each_field_invalidates_old_forms_and_review_is_versioned(self):
        stale = edit_data(self.client, self.url)
        stale["note"] = "<b>Черновик</b>"
        changes = [
            ("observed_at", (self.at - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")),
            ("appetite", "low"),
            ("activity", "high"),
            ("note", "Сохранено"),
            ("weight_kg", ""),
        ]
        for version, (field, value) in enumerate(changes, start=2):
            with self.subTest(field=field):
                data = edit_data(self.client, self.url)
                self.assertEqual(
                    self.client.post(self.url, {**data, field: value}).status_code, 302
                )
                conflict = self.client.post(self.url, stale)
                self.assertContains(conflict, "Наблюдение уже изменилось")
                self.assertContains(conflict, "&lt;b&gt;Черновик&lt;/b&gt;")
                self.assertIn(field, [d["key"] for d in conflict.context["differences"]])
                self.entry.refresh_from_db()
                self.assertEqual(self.entry.revision, version)
                stale.update(review=conflict.context["review"], transfer="note")
        self.assertContains(conflict, "Ниже обычного")
        self.assertContains(conflict, "Выше обычного")
        self.assertContains(conflict, "Сохранено")
        self.assertContains(conflict, (self.at - timedelta(hours=2)).strftime("%d.%m.%Y %H:%M"))
        self.assertIsNone(self.entry.weight_kg)
        self.assertNotIn(
            "weight", self.client.get(reverse("diary", args=[self.pet.pk])).context["charts"]
        )

    def test_unchanged_form_preserves_seconds_and_does_not_invalidate_other_tabs(self):
        timestamp = self.at.replace(second=42)
        self.pet.observations.update(observed_at=timestamp)
        data = edit_data(self.client, self.url)
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.observed_at, self.entry.revision), (timestamp, 2))
        self.assertEqual(self.client.post(self.url, {**data, "activity": "low"}).status_code, 302)
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.observed_at, self.entry.revision), (timestamp, 3))

    def test_missing_corrupt_duplicate_or_unrelated_version(self):
        data = edit_data(self.client, self.url)
        token = data.pop("revision")
        other = self.pet.observations.create(author=self.author, note="Вторая запись")
        other_token = ObservationForm(instance=other)["revision"].value()
        for value in (None, "", "1", token + "a", other_token, ["bad", token]):
            with self.subTest(value=value):
                post = {**data, "note": "Не сохранять"}
                if value is not None:
                    post["revision"] = value
                page = self.client.post(self.url, post)
                self.assertIn("revision", page.context["form"].errors)
                self.assertContains(page, "Открыть актуальное наблюдение")
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.revision, self.entry.note), (1, "После еды"))

    def test_deleted_record_cannot_be_recreated_by_post(self):
        data = edit_data(self.client, self.url)
        self.entry.delete()
        self.assertEqual(self.client.post(self.url, data).status_code, 404)
        self.assertFalse(self.pet.observations.exists())

    def test_access_revoked_after_validation_prevents_comparison_and_write(self):
        data = edit_data(self.client, self.url)

        def revoke(form, user):
            self.pet.observations.update(note="Скрытый текст")
            self.pet.access.all().delete()
            return save_observation(form, user)

        with patch("pets.views.save_observation", revoke):
            page = self.client.post(self.url, data)
        self.assertNotContains(page, "Скрытый текст", status_code=404)
        self.assertNotContains(page, self.pet.name, status_code=404)
        self.assertEqual(self.client.post(self.url, data).status_code, 404)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.note, "Скрытый текст")

    def test_reassigned_author_cannot_see_comparison(self):
        data = edit_data(self.client, self.url)

        def reassign(form, user):
            self.pet.observations.update(author=self.owner, note="Чужой текст")
            return save_observation(form, user)

        with patch("pets.views.save_observation", reassign):
            page = self.client.post(self.url, data)
        self.assertNotContains(page, "Чужой текст", status_code=404)
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.author, self.entry.note), (self.owner, "Чужой текст"))

    def test_admin_edit_invalidates_both_forms(self):
        data = edit_data(self.client, self.url)
        admin = Client()
        admin.force_login(get_user_model().objects.create_superuser("admin"))
        url = reverse("admin:pets_observation_change", args=[self.entry.pk])
        form = admin.get(url).context["adminform"].form
        post = {
            "pet": self.pet.pk,
            "author": self.author.pk,
            "observed_at_0": str(self.at.date()),
            "observed_at_1": str(self.at.time()),
            "weight_kg": "4,1",
            "note": "Из админки",
            "edit_version": form["edit_version"].value(),
            "_save": "Save",
        }
        self.assertContains(admin.post(url, {**post, "edit_version": ""}), "версия не указана")
        self.assertEqual(admin.post(url, post).status_code, 302)
        self.assertContains(self.client.post(self.url, data), "Из админки")
        self.assertContains(admin.post(url, {**post, "note": "Ошибка"}), "Наблюдение изменилось")
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.revision, self.entry.note), (2, "Из админки"))


class ConcurrentObservationTests(TransactionTestCase):
    def test_concurrent_edits_to_the_same_field(self):
        entry = self.submit_together([{"weight_kg": "3"}, {"weight_kg": "5"}])
        self.assertIn(entry.weight_kg, [Decimal(3), Decimal(5)])

    def test_concurrent_edits_to_different_fields(self):
        entry = self.submit_together([{"note": "После"}, {"weight_kg": "5"}])
        self.assertIn((entry.note, entry.weight_kg), [("После", Decimal(4)), ("До", Decimal(5))])

    def submit_together(self, edits):
        owner = get_user_model().objects.create_user("owner")
        pet = owner.pets.create(name="Луна", species="cat")
        entry = pet.observations.create(author=owner, weight_kg=Decimal(4), note="До")
        url = reverse("edit_observation", args=[pet.pk, entry.pk])
        clients = [Client(), Client()]
        for client in clients:
            client.force_login(owner)
        barrier = Barrier(2, timeout=10)

        def synchronized_save(form, user):
            barrier.wait()
            return save_observation(form, user)

        def submit(client, changes):
            try:
                data = edit_data(client, url)
                response = client.post(url, {**data, **changes})
                if response.status_code == 200:
                    self.assertContains(response, "Наблюдение уже изменилось")
                return response.status_code
            finally:
                connection.close()

        with (
            patch("pets.views.save_observation", synchronized_save),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(pool.map(submit, clients, edits))
        self.assertCountEqual(results, [302, 200])
        entry.refresh_from_db()
        self.assertEqual(entry.revision, 2)
        return entry
