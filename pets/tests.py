import re
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .forms import PetForm
from .models import Observation, Pet
from .queries import visible_pets


def photo_upload(size=(24, 16)):
    with Image.new("RGB", size, "orange") as image, BytesIO() as data:
        image.save(data, format="JPEG")
        return SimpleUploadedFile("photo.jpg", data.getvalue(), content_type="image/jpeg")


class PetPhotoTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner")
        self.client.force_login(self.owner)
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(self.settings(MEDIA_ROOT=directory))

    def test_create_pet_with_photo_and_serve_it_to_authorized_users(self):
        url = reverse("new_pet")
        form = self.client.get(url)
        self.assertContains(form, 'enctype="multipart/form-data"')
        self.assertContains(form, 'type="file" name="photo"')

        fields = {
            "name": "Рыжик",
            "species": "cat",
            "submission_id": form.context["form"]["submission_id"].value(),
        }
        response = self.client.post(url, {**fields, "photo": photo_upload((1600, 800))})
        repeated = self.client.post(url, {**fields, "photo": photo_upload()})
        pet = self.owner.pets.get(name="Рыжик")
        self.assertRedirects(response, reverse("pet", args=[pet.pk]))
        self.assertRedirects(repeated, response.url)
        photo_url = reverse("pet_photo", args=[pet.pk])
        self.assertContains(self.client.get(response.url), f'src="{photo_url}"')
        self.assertContains(self.client.get(reverse("pets")), f'src="{photo_url}"')
        # Exhaust the test client's iterator so it closes the response with
        # Django's request_finished connection cleanup disconnected.
        photo = self.client.get(photo_url)
        self.assertEqual(photo.status_code, 200)
        self.assertEqual(photo["Content-Type"], "image/webp")
        with Image.open(BytesIO(b"".join(photo.streaming_content))) as image:
            self.assertEqual((image.format, image.size), ("WEBP", (1024, 512)))
        self.assertTrue(photo.closed)

        family = get_user_model().objects.create_user("family")
        self.client.force_login(family)
        self.assertEqual(self.client.get(photo_url).status_code, 404)
        access = pet.access.create(user=family)
        photo = self.client.get(photo_url)
        self.assertEqual(photo.status_code, 200)
        self.assertTrue(b"".join(photo.streaming_content))
        self.assertTrue(photo.closed)
        access.delete()
        self.assertEqual(self.client.get(photo_url).status_code, 404)

    def test_rejects_non_image_upload(self):
        upload = SimpleUploadedFile("photo.jpg", b"plain text", content_type="image/jpeg")
        response = self.client.post(
            reverse("new_pet"),
            {"submission_id": uuid4(), "name": "Рыжик", "species": "cat", "photo": upload},
        )
        self.assertIn("photo", response.context["form"].errors)
        self.assertFalse(self.owner.pets.exists())

    def test_owner_adds_and_replaces_photo_for_existing_pet(self):
        pet = self.owner.pets.create(name="Рыжик", species="cat")
        edit_url = reverse("edit_pet", args=[pet.pk])
        pet_url = reverse("pet", args=[pet.pk])
        fields = {"name": pet.name, "species": pet.species}
        page = self.client.get(edit_url)
        self.assertContains(page, 'enctype="multipart/form-data"')
        fields["revision"] = page.context["form"]["revision"].value()
        self.assertRedirects(
            self.client.post(edit_url, {**fields, "photo": photo_upload()}), pet_url
        )
        pet.refresh_from_db()
        original = pet.photo
        self.assertTrue(original.storage.exists(original.name))

        fields["revision"] = self.client.get(edit_url).context["form"]["revision"].value()
        self.assertRedirects(self.client.post(edit_url, {**fields, "breed": "Сибирская"}), pet_url)
        pet.refresh_from_db()
        self.assertEqual(pet.breed, "Сибирская")
        self.assertEqual(pet.photo.name, original.name)

        fields["revision"] = self.client.get(edit_url).context["form"]["revision"].value()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(edit_url, {**fields, "photo": photo_upload((30, 20))})
            self.assertRedirects(response, pet_url)
            self.assertTrue(original.storage.exists(original.name))
        pet.refresh_from_db()
        self.assertNotEqual(pet.photo.name, original.name)
        self.assertFalse(original.storage.exists(original.name))
        self.assertTrue(pet.photo.storage.exists(pet.photo.name))

    def test_photo_removed_if_creation_rolls_back(self):
        save = Pet.save

        def fail_after_photo_save(instance, *args, **kwargs):
            result = save(instance, *args, **kwargs)
            if kwargs.get("update_fields") == ["photo"]:
                self.assertTrue(instance.photo.storage.exists(instance.photo.name))
                raise RuntimeError("Simulated database failure")
            return result

        with (
            patch.object(Pet, "save", fail_after_photo_save),
            self.assertRaisesMessage(RuntimeError, "Simulated database failure"),
        ):
            self.client.post(
                reverse("new_pet"),
                {
                    "submission_id": uuid4(),
                    "name": "Рыжик",
                    "species": "cat",
                    "photo": photo_upload(),
                },
            )
        self.assertFalse(self.owner.pets.exists())
        self.assertEqual(list(Path(settings.MEDIA_ROOT).rglob("*.webp")), [])

    def test_replacement_rollback_preserves_only_the_original_photo(self):
        self.client.post(
            reverse("new_pet"),
            {"submission_id": uuid4(), "name": "Рыжик", "species": "cat", "photo": photo_upload()},
        )
        pet = self.owner.pets.get()
        original_path = Path(pet.photo.path)
        original_revision = pet.revision
        save_once = PetForm.save_once

        def fail_after_save(form, **scope):
            saved, _ = save_once(form, **scope)
            self.assertTrue(saved.photo.storage.exists(saved.photo.name))
            raise RuntimeError("Simulated database failure")

        with (
            patch.object(PetForm, "save_once", fail_after_save),
            self.assertRaisesMessage(RuntimeError, "Simulated database failure"),
        ):
            self.client.post(
                reverse("edit_pet", args=[pet.pk]),
                {
                    "name": "Новое имя",
                    "species": "cat",
                    "photo": photo_upload(),
                    "revision": PetForm(instance=pet)["revision"].value(),
                },
            )
        pet.refresh_from_db()
        self.assertEqual(pet.name, "Рыжик")
        self.assertEqual(pet.revision, original_revision)
        self.assertEqual(list(Path(settings.MEDIA_ROOT).rglob("*.webp")), [original_path])
        self.assertEqual(Path(pet.photo.path), original_path)

    def test_deletion_is_in_collapsed_settings_and_cancel_returns_to_pet(self):
        pet = self.owner.pets.create(name="Рыжик", species="cat", photo=photo_upload())
        note = pet.observations.create(author=self.owner, note="Запись")
        pet_url = reverse("pet", args=[pet.pk])
        delete_url = reverse("delete_pet", args=[pet.pk])
        card = self.client.get(pet_url)
        self.assertContains(card, delete_url, count=1)
        sections = re.findall(r"<details([^>]*)>(.*?)</details>", card.content.decode(), re.DOTALL)
        settings_sections = [(attrs, body) for attrs, body in sections if delete_url in body]
        self.assertEqual(len(settings_sections), 1)
        attributes, content = settings_sections[0]
        self.assertNotIn("open", attributes)
        self.assertIn("Дополнительные настройки карточки</summary>", content)

        page = self.client.get(delete_url)
        self.assertContains(page, f"Удалить питомца «{pet.name}»?")
        self.assertContains(page, "без возможности восстановления")
        self.assertContains(page, "историю удалённых курсов")
        self.assertContains(page, "«Удалить курс»")
        links = re.findall(
            r'<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>', page.content.decode(), re.DOTALL
        )
        cancel_urls = [url for url, label in links if "Отмена" in label]
        self.assertEqual(cancel_urls, [pet_url])
        self.assertEqual(self.client.get(cancel_urls[0]).status_code, 200)
        self.assertQuerySetEqual(pet.observations.all(), [note])
        self.assertTrue(pet.photo.storage.exists(pet.photo.name))

    def test_delete_pet_requires_owner_and_csrf_protected_post(self):
        pet = self.owner.pets.create(name="Рыжик", species="cat")
        url = reverse("delete_pet", args=[pet.pk])
        self.client.force_login(get_user_model().objects.create_user("outsider"))
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url).status_code, 404)

        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        self.assertEqual(client.head(url).status_code, 200)
        self.assertEqual(client.get(url).status_code, 200)
        self.assertEqual(client.post(url).status_code, 403)
        token = client.cookies[settings.CSRF_COOKIE_NAME].value
        self.assertEqual(client.delete(url, HTTP_X_CSRFTOKEN=token).status_code, 405)
        self.assertTrue(self.owner.pets.filter(pk=pet.pk).exists())
        self.assertRedirects(client.post(url, {"csrfmiddlewaretoken": token}), reverse("pets"))

    def test_owner_confirms_pet_deletion_and_related_data_is_removed(self):
        self.client.post(
            reverse("new_pet"),
            {"submission_id": uuid4(), "name": "Рыжик", "species": "cat", "photo": photo_upload()},
        )
        pet = self.owner.pets.get(name="Рыжик")
        other = self.owner.pets.create(name="Туча", species="dog")
        family = get_user_model().objects.create_user("family")
        access = pet.access.create(user=family)
        observation = pet.observations.create(author=family, note="Запись")
        day = timezone.localdate()
        course = pet.courses.create(title="Курс", start_date=day, end_date=day)
        rx = course.prescriptions.create(
            medicine_name="Тест", dose_text="1 мл", start_date=day, end_date=day
        )
        slot = rx.slots.create(weekday=day.weekday(), local_time=timezone.localtime().time())
        intake = rx.intakes.create(planned_at=timezone.now(), marked_by=family)
        delete_url = reverse("delete_pet", args=[pet.pk])
        pet_url = reverse("pet", args=[pet.pk])

        with self.captureOnCommitCallbacks(execute=True):
            self.assertRedirects(self.client.post(delete_url), reverse("pets"))
            self.assertTrue(pet.photo.storage.exists(pet.photo.name))

        self.assertQuerySetEqual(self.owner.pets.all(), [other])
        self.assertFalse(pet.photo.storage.exists(pet.photo.name))
        self.assertEqual(self.client.get(pet_url).status_code, 404)
        for record in (access, observation, course, rx, slot, intake):
            with self.subTest(model=type(record).__name__):
                self.assertFalse(type(record).objects.filter(pk=record.pk).exists())

    def test_family_member_cannot_change_photo_or_delete_pet(self):
        pet = self.owner.pets.create(name="Рыжик", species="cat")
        family = get_user_model().objects.create_user("family")
        pet.access.create(user=family)
        self.client.force_login(family)
        delete_url = reverse("delete_pet", args=[pet.pk])
        edit_url = reverse("edit_pet", args=[pet.pk])

        card = self.client.get(reverse("pet", args=[pet.pk]))
        self.assertNotContains(card, delete_url)
        self.assertNotContains(card, "Дополнительные настройки карточки")
        self.assertEqual(self.client.get(delete_url).status_code, 404)
        self.assertEqual(self.client.post(delete_url).status_code, 404)
        response = self.client.post(
            edit_url, {"name": pet.name, "species": pet.species, "photo": photo_upload()}
        )
        self.assertEqual(response.status_code, 404)
        pet.refresh_from_db()
        self.assertFalse(pet.photo)


class PetEditingTests(TestCase):
    def test_edit_species_offers_only_animals_and_other_with_a_text_field(self):
        owner = get_user_model().objects.create_user("owner")
        self.client.force_login(owner)
        pet = owner.pets.create(name="Лапка", species="dog")
        url = reverse("edit_pet", args=[pet.pk])
        for path in (url, reverse("new_pet")):
            response = self.client.get(path)
            form = response.context["form"]
            self.assertEqual(list(form.fields["species"].choices), list(Pet.SPECIES.items()))
            self.assertNotContains(response, "Выберите вид")
            fields = list(form.fields)
            self.assertEqual(fields[fields.index("species") + 1], "custom_species")
        form = self.client.get(url).context["form"]
        self.assertEqual(form["species"].value(), "dog")
        response = self.client.post(
            url,
            {
                "name": pet.name,
                "species": "other",
                "custom_species": "Хорёк",
                "revision": form["revision"].value(),
            },
        )
        self.assertRedirects(response, reverse("pet", args=[pet.pk]))
        pet.refresh_from_db()
        self.assertEqual((pet.species, pet.get_species_display()), ("other", "Хорёк"))

    def test_custom_species_is_required_displayed_and_cleared_on_switch(self):
        owner = get_user_model().objects.create_user("owner")
        self.client.force_login(owner)
        url = reverse("new_pet")
        data = {"submission_id": uuid4(), "name": "Пушок", "species": "other", "breed": "Рекс"}
        for value in ("", "  "):
            response = self.client.post(url, {**data, "custom_species": value})
            self.assertIn("custom_species", response.context["form"].errors)
        self.assertFalse(owner.pets.exists())
        self.client.post(url, {**data, "custom_species": "  Кролик  "})
        pet = owner.pets.get()
        self.assertEqual(pet.custom_species, "Кролик")
        self.assertContains(self.client.get(reverse("pets")), "Кролик · Рекс")
        for page in ("pet", "print_report"):
            self.assertContains(self.client.get(reverse(page, args=[pet.pk])), "Кролик")
        url = reverse("edit_pet", args=[pet.pk])
        form = self.client.get(url).context["form"]
        self.assertEqual(form["custom_species"].value(), "Кролик")
        response = self.client.post(
            url,
            {
                "name": pet.name,
                "species": "dog",
                "custom_species": "Кролик",
                "revision": form["revision"].value(),
            },
        )
        self.assertEqual(response.status_code, 302)
        pet.refresh_from_db()
        self.assertEqual((pet.custom_species, pet.get_species_display()), ("", "Собака"))

    def test_profile_age_and_validation(self):
        owner = get_user_model().objects.create_user("owner")
        self.client.force_login(owner)
        data = {
            "submission_id": uuid4(),
            "name": "Пушок",
            "species": "cat",
            "sex": "male",
            "neuter_status": "neutered",
            "chronic_conditions": "Запись врача",
            "allergies": "Пыльца",
            "birth_date": timezone.localdate() + timedelta(days=1),
        }
        url = reverse("new_pet")
        self.assertContains(self.client.post(url, data), "Дата рождения не может быть в будущем")
        self.assertFalse(owner.pets.exists())
        data["birth_date"] = date(2024, 2, 29)
        self.client.post(url, data)
        pet = owner.pets.get()
        for today, expected in [
            (date(2024, 3, 11), "11 дней"),
            (date(2024, 3, 29), "1 месяц"),
            (date(2025, 2, 28), "1 год"),
            (date(2026, 4, 29), "2 года 2 месяца"),
        ]:
            with patch("django.utils.timezone.localdate", return_value=today):
                self.assertEqual(pet.age, expected)
        for page in ("pet", "print_report"):
            response = self.client.get(reverse(page, args=[pet.pk]))
            for value in ("Пыльца", "Запись врача", "Самец", "Кастрация", "29.02.2024"):
                self.assertContains(response, value)

    def test_edit_unknown_pet_does_not_create_one(self):
        owner = get_user_model().objects.create_user("owner")
        self.client.force_login(owner)
        url = reverse("edit_pet", args=[0])

        self.assertEqual(self.client.get(url).status_code, 404)
        response = self.client.post(
            url, {"submission_id": uuid4(), "name": "New pet", "species": "cat"}
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(owner.pets.exists())


class RegistrationTests(TestCase):
    def test_unicode_identity(self):
        import unicodedata

        from django.db import IntegrityError, transaction

        from .forms import ShareForm

        password = "Test-" + uuid4().hex
        name = unicodedata.normalize("NFD", "Семейный")
        user = get_user_model().objects.create_user(name, password=password)
        owner = get_user_model().objects.create_user("Boss")
        pet = owner.pets.create(name="Кот", species="cat")
        for variant in (name, "семейный", "СЕМЕЙНЫЙ"):
            form = ShareForm({"username": variant}, pet=pet)
            self.assertTrue(form.is_valid(), form.errors)
            self.assertEqual(form.cleaned_data["username"], user)
            self.assertEqual(
                self.client.post(
                    reverse("login"), {"username": variant, "password": password}
                ).status_code,
                302,
            )
            self.client.logout()
        with self.assertRaises(IntegrityError), transaction.atomic():
            get_user_model().objects.create_user("семейный")
        self.assertContains(
            self.client.post(
                reverse("register"),
                {"username": "семейный", "password1": password, "password2": password},
            ),
            "уже",
        )
        self.client.force_login(get_user_model().objects.create_superuser("admin"))
        pet.observations.create(author=owner, note="Ёжик")
        for model, q in [("pet", "КОТ"), ("observation", "ёж"), ("observation", "bOSS")]:
            page = self.client.get(reverse(f"admin:pets_{model}_changelist"), {"q": q})
            self.assertEqual(page.context["cl"].result_count, 1)

    def test_concurrent_signup_keeps_the_first_account_and_shows_a_form_error(self):
        save = UserCreationForm.save

        def register_other_user(form, *args, **kwargs):
            get_user_model().objects.create_user(form.instance.username.lower())
            return save(form, *args, **kwargs)

        password = "Test-" + uuid4().hex
        for username in ("first", "SECOND"):
            with self.subTest(username=username):
                with patch.object(UserCreationForm, "save", register_other_user):
                    page = self.client.post(
                        reverse("register"),
                        {"username": username, "password1": password, "password2": password},
                    )
                self.assertEqual(page.status_code, 200)
                self.assertIn("username", page.context["form"].errors)
                self.assertNotIn("_auth_user_id", self.client.session)
                original = get_user_model().objects.get(username__iexact=username)
                self.assertFalse(original.has_usable_password())


class SectionNavigationTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner")
        self.member = get_user_model().objects.create_user("member")
        self.pet = self.owner.pets.create(name="Ириска", species="cat")
        self.pet.access.create(user=self.member)
        self.client.force_login(self.member)

    def test_return_to_accessible_pet_and_preserve_report_filters(self):
        self.member.pets.create(name="Бублик", species="dog")
        today = timezone.localdate()
        course = self.pet.courses.create(title="Курс", start_date=today, end_date=today)
        filters = {"start_date": today, "end_date": today, "course": course.pk}
        for section, view in (("pets", "pet"), ("diaries", "diary"), ("reports", "report")):
            with self.subTest(section=section):
                page = self.client.get(reverse(section), {"resume": self.pet.pk, **filters})
                query = filters if view == "report" else None
                self.assertRedirects(page, reverse(view, args=[self.pet.pk], query=query))

    def test_stale_menu_links_fall_back_without_exposing_revoked_data(self):
        self.pet.access.all().delete()
        for section, view in (("pets", "pet"), ("diaries", "diary"), ("reports", "report")):
            with self.subTest(section=section):
                page = self.client.get(reverse(section), {"resume": self.pet.pk}, follow=True)
                self.assertNotContains(page, self.pet.name)
                self.assertEqual(
                    self.client.get(reverse(view, args=[self.pet.pk])).status_code, 404
                )


class DiaryTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner")
        self.family = get_user_model().objects.create_user("family")
        self.pet = Pet.objects.create(name="Туча", species="dog", owner=self.owner)
        self.pet.access.create(user=self.family)
        self.client.force_login(self.family)

    def test_observation_date_must_fit_the_report_period(self):
        url = reverse("observe", args=[self.pet.pk])
        data = {"submission_id": uuid4(), "note": "Прогулка"}
        for value in ("0001-01-01T00:00", "0001-12-31T23:59"):
            with self.subTest(value=value):
                page = self.client.post(url, {**data, "observed_at": value})
                self.assertIn("observed_at", page.context["form"].errors)
        self.assertFalse(self.pet.observations.exists())
        response = self.client.post(url, {**data, "observed_at": "0002-01-01T00:00"})
        self.assertRedirects(response, reverse("diary", args=[self.pet.pk]))

    def test_edit_unknown_observation_does_not_create_one(self):
        url = reverse("edit_observation", args=[self.pet.pk, 0])
        data = {
            "submission_id": uuid4(),
            "observed_at": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
            "note": "New observation",
        }

        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, data).status_code, 404)
        self.assertFalse(self.pet.observations.exists())

    def test_diary_shows_reset_hint_only_with_weight_chart(self):
        url = reverse("diary", args=[self.pet.pk])
        self.assertNotContains(self.client.get(url), "weight-hint")
        self.pet.observations.create(
            author=self.owner, observed_at=timezone.now(), weight_kg=Decimal("4.000")
        )
        page = self.client.get(url)
        self.assertContains(page, 'aria-describedby="weight-hint"')
        self.assertContains(page, 'id="weight-hint"')
        self.assertContains(page, "Дважды нажмите на график")

    def test_latest_weight_ignores_notes_without_weight_and_breaks_ties(self):
        now = timezone.now()
        measured_at = now - timedelta(hours=1)
        self.pet.observations.create(
            author=self.owner, observed_at=measured_at, weight_kg=Decimal("3.000")
        )
        self.pet.observations.create(
            author=self.owner, observed_at=measured_at, weight_kg=Decimal("4.000")
        )
        self.pet.observations.create(
            author=self.owner,
            observed_at=measured_at - timedelta(days=1),
            weight_kg=Decimal("2.000"),
        )
        self.pet.observations.create(author=self.owner, observed_at=now, note="No weight")

        self.assertEqual(visible_pets(self.family).get(pk=self.pet.pk).weight, Decimal("4.000"))

    def test_weight_accepts_a_comma_or_a_point_on_create_and_edit(self):
        create = reverse("observe", args=[self.pet.pk])
        data = {
            "submission_id": uuid4(),
            "observed_at": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
            "weight_kg": "4,025",
        }
        self.assertContains(self.client.get(create), 'inputmode="decimal"')
        self.assertEqual(self.client.post(create, data).status_code, 302)
        entry = self.pet.observations.get()
        self.assertEqual(entry.weight_kg, Decimal("4.025"))
        edit = reverse("edit_observation", args=[self.pet.pk, entry.pk])
        page = self.client.get(edit)
        self.assertContains(page, 'value="4,025"')
        data["revision"] = page.context["form"]["revision"].value()
        page = self.client.post(edit, {**data, "weight_kg": "0.001"}, follow=True)
        self.assertContains(page, "0,001 кг")
        entry.refresh_from_db()
        self.assertEqual(entry.weight_kg, Decimal("0.001"))

    def test_invalid_weight_only_reports_the_field_error(self):
        url = reverse("observe", args=[self.pet.pk])
        for weight in ("0", "-1", "4,0001", "1,2.3", "NaN"):
            with self.subTest(weight=weight):
                data = {
                    "submission_id": uuid4(),
                    "observed_at": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
                    "weight_kg": weight,
                }
                page = self.client.post(url, data)
                self.assertEqual(set(page.context["form"].errors), {"weight_kg"})
        self.assertFalse(self.pet.observations.exists())

    def test_only_repeated_submissions_of_the_same_form_are_ignored(self):
        url = reverse("observe", args=[self.pet.pk])
        first = self.client.get(url)
        second = self.client.get(url)
        self.assertContains(first, 'type="hidden" name="submission_id"')
        data = {
            "submission_id": first.context["form"]["submission_id"].value(),
            "observed_at": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
            "note": "Прогулка",
        }
        for _ in range(2):
            self.assertRedirects(self.client.post(url, data), reverse("diary", args=[self.pet.pk]))
        self.assertEqual(self.pet.observations.count(), 1)

        data["submission_id"] = second.context["form"]["submission_id"].value()
        self.client.post(url, data)
        self.assertEqual(self.pet.observations.count(), 2)

    def test_invalid_submission_can_be_corrected_and_retried(self):
        url = reverse("observe", args=[self.pet.pk])
        data = {"observed_at": timezone.localtime().strftime("%Y-%m-%dT%H:%M"), "note": "Сон"}
        for invalid in ("", "bad-id"):
            result = self.client.post(url, {**data, "submission_id": invalid})
            self.assertIn("submission_id", result.context["form"].errors)
        data["submission_id"] = str(uuid4())
        error = self.client.post(url, {**data, "note": ""})
        self.assertEqual(error.context["form"]["submission_id"].value(), data["submission_id"])
        self.assertFalse(self.pet.observations.exists())
        self.client.post(url, data)
        self.assertEqual(self.pet.observations.get().note, "Сон")

    def test_same_submission_id_is_scoped_to_author_and_pet(self):
        other = self.owner.pets.create(name="Мира", species="cat")
        data = {
            "submission_id": uuid4(),
            "observed_at": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
            "note": "Сон",
        }
        url = reverse("observe", args=[self.pet.pk])
        self.client.post(url, data)
        self.client.force_login(self.owner)
        self.client.post(url, data)
        self.client.post(reverse("observe", args=[other.pk]), data)
        self.assertCountEqual(
            self.pet.observations.values_list("author", flat=True), [self.family.pk, self.owner.pk]
        )
        self.assertEqual(other.observations.get().author, self.owner)

    def test_member_edits_own_note_and_cannot_change_pet_or_author(self):
        note = self.pet.observations.create(author=self.family, note="Первая запись")
        other = Pet.objects.create(name="Мира", species="cat", owner=self.owner)
        url = reverse("edit_observation", args=[self.pet.pk, note.pk])
        result = self.client.post(
            url,
            {
                "revision": self.client.get(url).context["form"]["revision"].value(),
                "note": "Исправлено",
                "observed_at": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
                "author": self.owner.pk,
                "pet": other.pk,
            },
        )
        self.assertRedirects(result, reverse("diary", args=[self.pet.pk]))
        note.refresh_from_db()
        self.assertEqual((note.note, note.author, note.pet), ("Исправлено", self.family, self.pet))

    def test_revoke_keeps_history_and_removes_access_to_existing_note(self):
        note = self.pet.observations.create(author=self.family, note="Сохраняется")
        self.pet.access.all().delete()
        self.assertEqual(
            self.client.get(reverse("edit_observation", args=[self.pet.pk, note.pk])).status_code,
            404,
        )
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse("diary", args=[self.pet.pk])), "Сохраняется")

    def test_pet_owner_is_always_current_user(self):
        response = self.client.post(
            reverse("new_pet"),
            {"submission_id": uuid4(), "name": "Бублик", "species": "cat", "owner": self.owner.pk},
        )
        pet = Pet.objects.get(name="Бублик")
        self.assertEqual(pet.owner, self.family)
        self.assertRedirects(response, reverse("pet", args=[pet.pk]))


class ObservationAdminTests(TestCase):
    def test_admin_accepts_localized_weight(self):
        admin = get_user_model().objects.create_superuser("vet-admin")
        self.client.force_login(admin)
        pet = admin.pets.create(name="Луна", species="cat")
        fields = {
            "pet": pet.pk,
            "author": admin.pk,
            "view_zone": timezone.get_current_timezone_name(),
            "observed_at_0": str(timezone.localdate() - timedelta(days=1)),
            "observed_at_1": "12:00",
            "weight_kg": "4,1",
            "_save": "Save",
        }
        response = self.client.post(reverse("admin:pets_observation_add"), fields)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(pet.observations.get().weight_kg, Decimal("4.1"))

    def test_empty_and_future_observations_are_rejected(self):
        admin = get_user_model().objects.create_superuser("vet-admin")
        self.client.force_login(admin)
        pet = admin.pets.create(name="Ириска", species="cat")
        past = str(timezone.localdate() - timedelta(days=1))
        future = str(timezone.localdate() + timedelta(days=1))
        fields = {
            "pet": pet.pk,
            "author": admin.pk,
            "view_zone": timezone.get_current_timezone_name(),
            "observed_at_0": past,
            "observed_at_1": "12:00:00",
            "note": "",
            "_save": "Save",
        }
        url = reverse("admin:pets_observation_add")
        response = self.client.post(url, fields)
        self.assertIn("__all__", response.context["adminform"].form.errors)
        response = self.client.post(url, {**fields, "observed_at_0": future, "note": "Note"})
        self.assertIn("observed_at", response.context["adminform"].form.errors)
        early = {**fields, "observed_at_0": "0001-01-01", "observed_at_1": "00:00", "note": "Note"}
        response = self.client.post(url, early)
        self.assertIn("observed_at", response.context["adminform"].form.errors)
        self.assertFalse(Observation.objects.exists())
        self.assertEqual(self.client.post(url, {**fields, "note": "Note"}).status_code, 302)
        entry = Observation.objects.get()
        url = reverse("admin:pets_observation_change", args=[entry.pk])
        fields["edit_version"] = (
            self.client.get(url).context["adminform"].form["edit_version"].value()
        )
        response = self.client.post(url, fields)
        self.assertIn("__all__", response.context["adminform"].form.errors)
        entry.refresh_from_db()
        self.assertEqual(entry.note, "Note")
