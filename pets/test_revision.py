from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from .forms import PetForm
from .models import Pet
from .tests import photo_upload
from .views import save_pet


def edit_data(client, url):
    form = client.get(url).context["form"]
    return {f.name: f.value() or "" for f in form if f.name != "photo"}


class PetRevisionTests(TestCase):
    def setUp(self):
        self.media = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(self.settings(MEDIA_ROOT=self.media))
        self.owner = get_user_model().objects.create_user("owner")
        self.pet = self.owner.pets.create(name="Луна", species="cat")
        self.url = reverse("edit_pet", args=[self.pet.pk])
        self.other = Client()
        for client in (self.client, self.other):
            client.force_login(self.owner)

    def test_conflict_requires_review_then_explicit_save_of_chosen_fields(self):
        first = edit_data(self.client, self.url)
        second = edit_data(self.other, self.url)
        self.assertNotIn("submission_id", first)
        first.update(allergies="Курица\nПыльца", sex="female", birth_date="2020-03-01")
        second.update(breed="Сибирская", chronic_conditions="<b>Текст</b>")
        self.assertEqual(self.client.post(self.url, first).status_code, 302)
        conflict = self.other.post(self.url, second)
        self.assertContains(conflict, "Карточка уже изменилась")
        for value in ("Курица<br>Пыльца", "Самка", "01.03.2020", "Сибирская", "&lt;b&gt;"):
            self.assertContains(conflict, value)
        self.assertNotContains(conflict, "<b>Текст</b>")
        self.assertEqual(
            {d["key"] for d in conflict.context["differences"]},
            {"allergies", "breed", "chronic_conditions", "sex", "birth_date"},
        )
        draft = conflict.context["form"]
        self.assertEqual(draft["chronic_conditions"].value(), second["chronic_conditions"])
        self.assertEqual(draft["revision"].value(), second["revision"])
        self.assertContains(self.other.post(self.url, second), "Карточка уже изменилась")
        review = self.other.post(
            self.url, {**second, "review": conflict.context["review"], "transfer": "breed"}
        )
        self.pet.refresh_from_db()
        self.assertEqual(
            (self.pet.revision, self.pet.breed, self.pet.allergies), (2, "", first["allergies"])
        )
        form = review.context["form"]
        self.assertEqual(form["breed"].value(), second["breed"])
        self.assertEqual(form["allergies"].value(), first["allergies"])
        self.assertNotEqual(form["revision"].value(), second["revision"])
        data = {field.name: field.value() or "" for field in form if field.name != "photo"}
        self.assertEqual(self.other.post(self.url, data).status_code, 302)
        self.pet.refresh_from_db()
        self.assertEqual((self.pet.revision, self.pet.breed), (3, second["breed"]))
        self.assertEqual(self.pet.allergies, first["allergies"])
        self.assertEqual(self.pet.chronic_conditions, "")

    def test_more_changes_during_review_require_another_comparison(self):
        data = {**edit_data(self.client, self.url), "breed": "Сибирская"}
        self.pet.allergies = "Пыльца"
        self.pet.save(update_fields=["allergies"])
        conflict = self.client.post(self.url, data)
        Pet.objects.filter(pk=self.pet.pk).update(allergies="Курица")
        again = self.client.post(
            self.url, {**data, "review": conflict.context["review"], "transfer": "allergies"}
        )
        self.assertContains(again, "Карточка уже изменилась")
        self.assertContains(again, "Курица")
        self.pet.refresh_from_db()
        self.assertEqual((self.pet.revision, self.pet.allergies), (3, "Курица"))

    def test_species_and_custom_name_are_reviewed_together(self):
        data = edit_data(self.client, self.url)
        data.update(species="other", custom_species="Хомяк")
        self.pet.species = "other"
        self.pet.custom_species = "Кролик"
        self.pet.save()
        conflict = self.client.post(self.url, data)
        self.assertEqual(
            conflict.context["differences"],
            [{"key": "species", "label": "Вид", "current": "Кролик", "entered": "Хомяк"}],
        )
        draft = self.client.post(
            self.url, {**data, "review": conflict.context["review"], "transfer": "species"}
        ).context["form"]
        self.assertEqual(draft["custom_species"].value(), "Хомяк")
        self.assertEqual(draft["species"].value(), "other")

    def test_noop_does_not_invalidate_another_tab(self):
        data = edit_data(self.client, self.url)
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.pet.save()
        Pet.objects.filter(pk=self.pet.pk).update(name=self.pet.name)
        self.pet.refresh_from_db()
        self.assertEqual(self.pet.revision, 1)

    def test_missing_corrupt_or_other_pet_revision_never_writes(self):
        data = edit_data(self.client, self.url)
        token = data.pop("revision")
        another = self.owner.pets.create(name="Туча", species="cat")
        other_token = PetForm(instance=another)["revision"].value()
        for value in (None, "", "-1", "1", "bad", token + "a", other_token, ["bad", token]):
            with self.subTest(value=value), patch.object(self.pet.photo.storage, "save") as save:
                post = {**data, "breed": "Сибирская", "photo": photo_upload()}
                if value is not None:
                    post["revision"] = value
                response = self.client.post(self.url, post)
                self.assertIn("revision", response.context["form"].errors)
                self.assertContains(response, "выберите файл заново")
                save.assert_not_called()
        self.pet.refresh_from_db()
        self.assertEqual((self.pet.revision, self.pet.breed), (1, ""))

    def test_stale_replacement_never_touches_storage(self):
        first = edit_data(self.client, self.url)
        second = edit_data(self.other, self.url)
        self.client.post(self.url, {**first, "allergies": "Пыльца", "photo": photo_upload()})
        self.pet.refresh_from_db()
        original = self.pet.photo
        with (
            patch.object(original.storage, "save") as save,
            patch.object(original.storage, "delete") as delete,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.other.post(
                self.url, {**second, "breed": "Мейн-кун", "photo": photo_upload((40, 50))}
            )
        save.assert_not_called()
        delete.assert_not_called()
        self.assertContains(response, reverse("pet_photo", args=[self.pet.pk]))
        self.assertContains(response, "photo.jpg")
        self.assertContains(response, "выберите файл заново")
        self.pet.refresh_from_db()
        self.assertEqual((self.pet.photo, self.pet.allergies), (original, "Пыльца"))
        self.assertEqual(list(self.media.rglob("*.webp")), [Path(original.path)])

    def test_storage_fails_after_creating_file(self):
        self.client.post(self.url, {**edit_data(self.client, self.url), "photo": photo_upload()})
        self.pet.refresh_from_db()
        original = self.pet.photo
        save = original.storage.save

        def partial_write(*args, **kwargs):
            save(*args, **kwargs)
            raise OSError("disk full")

        data = edit_data(self.client, self.url)
        with (
            patch.object(original.storage, "save", partial_write),
            self.assertLogs("pets.views", "ERROR"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                self.url, {**data, "breed": "Мейн-кун", "photo": photo_upload()}
            )
        self.assertContains(response, "Не удалось сохранить фотографию")
        self.assertContains(response, "Мейн-кун")
        self.pet.refresh_from_db()
        self.assertEqual((self.pet.photo, self.pet.revision, self.pet.breed), (original, 2, ""))
        self.assertEqual(list(self.media.rglob("*.webp")), [Path(original.path)])

    def test_family_post_and_owner_change_after_validation(self):
        data = edit_data(self.client, self.url)
        member = get_user_model().objects.create_user("member")
        self.pet.access.create(user=member)
        self.other.force_login(member)
        post = {**data, "name": "Чужая правка", "owner": self.owner.pk}
        self.assertEqual(self.other.post(self.url, post).status_code, 404)

        def transfer(form, owner):
            Pet.objects.filter(pk=self.pet.pk).update(owner=member)
            return save_pet(form, owner)

        with (
            patch("pets.views.save_pet", transfer),
            patch.object(self.pet.photo.storage, "save") as save,
        ):
            response = self.client.post(self.url, {**post, "photo": photo_upload()})
        self.assertEqual(response.status_code, 404)
        save.assert_not_called()
        self.pet.refresh_from_db()
        self.assertEqual((self.pet.name, self.pet.owner), ("Луна", member))

    def test_earliest_observation_limits_owner_and_admin_birth_date(self):
        draft = edit_data(self.client, self.url)
        for day in (14, 17):
            self.pet.observations.create(
                author=self.owner,
                observed_at=datetime(2026, 12, day, 19, tzinfo=UTC),
                note="Наблюдение",
            )
        draft["birth_date"] = "2026-12-16"
        self.assertContains(self.client.post(self.url, draft), "позже первого наблюдения")
        self.other.force_login(get_user_model().objects.create_superuser("admin"))
        url = reverse("admin:pets_pet_change", args=[self.pet.pk])
        form = self.other.get(url).context["adminform"].form
        admin_data = {
            "owner": self.owner.pk,
            "name": self.pet.name,
            "species": "cat",
            "birth_date": "2026-12-16",
            "edit_version": form["edit_version"].value(),
            "_save": "Save",
        }
        self.assertContains(self.other.post(url, admin_data), "позже первого наблюдения")
        self.pet.refresh_from_db()
        self.assertEqual((self.pet.birth_date, self.pet.revision), (None, 1))
        draft["birth_date"] = "2026-12-15"
        self.assertEqual(self.client.post(self.url, draft).status_code, 302)
        self.pet.refresh_from_db()
        self.assertEqual(self.pet.birth_date, date(2026, 12, 15))
        self.assertEqual(self.pet.observations.count(), 2)

    def test_admin_invalidates_owner_form_and_rejects_stale_admin_post(self):
        data = edit_data(self.client, self.url)
        self.other.force_login(get_user_model().objects.create_superuser("admin"))
        url = reverse("admin:pets_pet_change", args=[self.pet.pk])
        admin_form = self.other.get(url).context["adminform"].form
        post = {
            "owner": self.owner.pk,
            "name": self.pet.name,
            "species": self.pet.species,
            "allergies": "Пыльца",
            "edit_version": admin_form["edit_version"].value(),
            "_save": "Save",
        }
        self.assertEqual(self.other.post(url, post).status_code, 302)
        self.assertContains(self.client.post(self.url, data), "Карточка уже изменилась")
        stale = self.other.post(url, {**post, "allergies": ""})
        self.assertContains(stale, "Карточка изменилась")
        self.pet.refresh_from_db()
        self.assertEqual((self.pet.revision, self.pet.allergies), (2, "Пыльца"))


class ConcurrentPetTests(TransactionTestCase):
    def test_concurrent_posts_only_one_wins(self):
        owner = get_user_model().objects.create_user("owner")
        pet = owner.pets.create(name="Луна", species="cat")
        url = reverse("edit_pet", args=[pet.pk])
        clients = [Client(), Client()]
        for client in clients:
            client.force_login(owner)
        barrier = Barrier(2, timeout=10)
        connections = set()

        def synchronized_save(form, owner):
            connections.add(id(connection.connection))
            barrier.wait()
            return save_pet(form, owner)

        def submit(client, changes):
            try:
                data = edit_data(client, url)
                response = client.post(url, {**data, **changes})
                if response.status_code == 200:
                    self.assertContains(response, "Карточка уже изменилась")
                return response.status_code
            finally:
                connection.close()

        with (
            patch("pets.views.save_pet", synchronized_save),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(
                pool.map(submit, clients, [{"allergies": "Пыльца"}, {"breed": "Мейн-кун"}])
            )
        self.assertEqual(len(connections), 2)
        self.assertCountEqual(results, [302, 200])
        pet.refresh_from_db()
        self.assertEqual(pet.revision, 2)
        self.assertIn((pet.allergies, pet.breed), [("Пыльца", ""), ("", "Мейн-кун")])
