from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Pet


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
