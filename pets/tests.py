from contextlib import closing
from io import BytesIO
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .models import Pet


class PetPhotoTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner")
        self.client.force_login(self.owner)

    def test_create_pet_with_photo_and_serve_it_to_authorized_users(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(self.settings(MEDIA_ROOT=directory))
        url = reverse("new_pet")
        form = self.client.get(url)
        self.assertContains(form, 'enctype="multipart/form-data"')
        self.assertContains(form, 'type="file" name="photo"')
        with Image.new("RGB", (1600, 800), "orange") as image, BytesIO() as data:
            image.save(data, format="JPEG")
            upload = SimpleUploadedFile("photo.jpg", data.getvalue(), content_type="image/jpeg")

        response = self.client.post(url, {"name": "Рыжик", "species": "cat", "photo": upload})
        pet = self.owner.pets.get(name="Рыжик")
        self.assertRedirects(response, reverse("pet", args=[pet.pk]))
        photo_url = reverse("pet_photo", args=[pet.pk])
        self.assertContains(self.client.get(response.url), f'src="{photo_url}"')
        self.assertContains(self.client.get(reverse("pets")), f'src="{photo_url}"')
        with closing(self.client.get(photo_url)) as photo:
            self.assertEqual(photo.status_code, 200)
            self.assertEqual(photo["Content-Type"], "image/webp")
            with Image.open(BytesIO(b"".join(photo.streaming_content))) as image:
                self.assertEqual((image.format, image.size), ("WEBP", (1024, 512)))

        family = get_user_model().objects.create_user("family")
        self.client.force_login(family)
        self.assertEqual(self.client.get(photo_url).status_code, 404)
        access = pet.access.create(user=family)
        with closing(self.client.get(photo_url)) as photo:
            self.assertEqual(photo.status_code, 200)
        access.delete()
        self.assertEqual(self.client.get(photo_url).status_code, 404)

    def test_rejects_non_image_upload(self):
        upload = SimpleUploadedFile("photo.jpg", b"plain text", content_type="image/jpeg")
        response = self.client.post(
            reverse("new_pet"), {"name": "Рыжик", "species": "cat", "photo": upload}
        )
        self.assertIn("photo", response.context["form"].errors)
        self.assertFalse(self.owner.pets.exists())


class DiaryTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner")
        self.family = get_user_model().objects.create_user("family")
        self.pet = Pet.objects.create(name="Туча", species="dog", owner=self.owner)
        self.pet.access.create(user=self.family)
        self.client.force_login(self.family)

    def test_member_edits_own_note_and_cannot_change_pet_or_author(self):
        note = self.pet.observations.create(author=self.family, note="Первая запись")
        other = Pet.objects.create(name="Мира", species="cat", owner=self.owner)
        result = self.client.post(
            reverse("edit_observation", args=[self.pet.pk, note.pk]),
            {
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
            reverse("new_pet"), {"name": "Бублик", "species": "cat", "owner": self.owner.pk}
        )
        pet = Pet.objects.get(name="Бублик")
        self.assertEqual(pet.owner, self.family)
        self.assertRedirects(response, reverse("pet", args=[pet.pk]))
