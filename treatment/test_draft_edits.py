from concurrent.futures import ThreadPoolExecutor
from datetime import date, time, timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from pets.models import Pet

from . import prescriptions
from .forms import CourseForm, PrescriptionForm, Slots
from .models import Course, PrescriptionSlot
from .services import schedule

DAY = date(2027, 1, 4)


class DraftFixture:
    def setUp(self):
        super().setUp()
        self.owner = get_user_model().objects.create_user("owner")
        self.pet = Pet.objects.create(owner=self.owner, name="Луна", species="cat")
        self.course = self.pet.courses.create(
            title="Курс", start_date=DAY, end_date=DAY + timedelta(days=6)
        )
        self.rx = self.course.prescriptions.create(
            medicine_name="Пример", dose_text="1 мл", start_date=DAY, end_date=DAY
        )
        self.rx.slots.create(weekday=0, local_time=time(8))
        self.edit = reverse("edit_rx", args=[self.rx.pk])
        self.preview = reverse("rx", args=[self.rx.pk])
        self.publish = reverse("publish", args=[self.rx.pk])
        self.edit_course = reverse("edit_course", args=[self.course.pk])
        self.client.force_login(self.owner)

    def draft_data(self, dose="2 мл", hour="12:30"):
        form = self.client.get(self.edit).context["form"]
        return {
            "edit_version": form["edit_version"].value(),
            "medicine_name": self.rx.medicine_name,
            "dose_text": dose,
            "start_date": DAY,
            "end_date": DAY,
            "schedule": "weekly",
            "slots-TOTAL_FORMS": 1,
            "slots-INITIAL_FORMS": 1,
            "slots-0-weekday": 0,
            "slots-0-local_time": hour,
        }

    def assert_schedule(self, dose, hour):
        self.rx.refresh_from_db()
        self.assertEqual(self.rx.dose_text, dose)
        self.assertEqual(schedule.slot_pairs(self.rx), [(0, hour)])


class DraftEditTests(DraftFixture, TestCase):
    def course_data(self):
        form = self.client.get(self.edit_course).context["form"]
        return {
            "edit_version": form["edit_version"].value(),
            "title": "Изменённый курс",
            "start_date": DAY,
            "end_date": DAY + timedelta(days=3),
        }

    def test_second_window_keeps_entered_rows_but_cannot_overwrite_first(self):
        first = self.draft_data()
        second = self.draft_data("3 мл", "17:45")
        second.update(
            {
                "schedule": "once",
                "slots-0-weekday": -1,
                "slots-TOTAL_FORMS": 3,
                "slots-1-weekday": -1,
                "slots-1-local_time": "21:35",
                "slots-1-DELETE": "on",
                "slots-1-paused": "1",
                "slots-1-weekly_day": "5",
                "slots-1-split_day": "-3",
                "slots-2-weekday": 2,
                "slots-2-local_time": "18:15",
                "slots-2-DELETE": "on",
            }
        )
        self.assertRedirects(self.client.post(self.edit, first), self.preview)
        slot = self.rx.slots.get()
        for _ in range(2):
            page = self.client.post(self.edit, second)
            for value in (
                "Сейчас сохранено",
                "2 мл",
                "12:30",
                "Вы ввели",
                "3 мл",
                "17:45",
                "Заново проверить предпросмотр",
                self.preview,
            ):
                self.assertContains(page, value)
            self.assertNotContains(page, "data-save")
            self.assertEqual(page.context["form"]["edit_version"].value(), second["edit_version"])
            rows = page.context["slots"]
            self.assertEqual(len(rows), 3)
            for field in ("local_time", "weekly_day", "split_day", "paused"):
                self.assertEqual(rows[1][field].value(), second[f"slots-1-{field}"])
            self.assertTrue(rows[1]["DELETE"].value())
            self.assertTrue(rows[2]["DELETE"].value())
            self.assertContains(page, 'name="slots-2-local_time" value="18:15"')
            self.assertEqual(self.rx.slots.get(), slot)
            self.assert_schedule("2 мл", time(12, 30))
            self.assertEqual(self.rx.schedule, "weekly")

    def test_only_slots_change_after_validation(self):
        data = self.draft_data()
        validate = prescriptions.valid_draft

        def change_time(form, slots):
            self.assertTrue(validate(form, slots))
            self.rx.slots.update(local_time=time(10))
            return True

        with patch.object(prescriptions, "valid_draft", change_time):
            page = self.client.post(self.edit, data)
        self.assertContains(page, "10:00")
        self.assert_schedule("1 мл", time(10))

    def test_dose_alone_invalidates_time_edit_even_with_unchanged_slot_ids(self):
        data = self.draft_data("1 мл")
        slot = self.rx.slots.get()
        self.rx.dose_text = "4 мл"
        self.rx.save(update_fields=["dose_text"])
        page = self.client.post(self.edit, data)
        self.assertContains(page, "4 мл")
        self.assertContains(page, 'value="12:30"')
        self.assertEqual(self.rx.slots.get(), slot)
        self.assert_schedule("4 мл", time(8))

    def test_course_cannot_shrink_past_a_draft_extended_during_validation(self):
        data = self.course_data()
        validate = CourseForm.is_valid

        def extend_draft(form):
            self.assertTrue(validate(form))
            self.rx.end_date = self.course.end_date
            self.rx.save(update_fields=["end_date"])
            return True

        with patch.object(CourseForm, "is_valid", extend_draft):
            page = self.client.post(self.edit_course, data)
        self.assertContains(page, "Ваши правки не сохранены")
        self.course.refresh_from_db()
        self.assertEqual(self.course.end_date, self.rx.end_date)
        self.assertEqual(self.course.title, "Курс")

    def test_course_change_invalidates_both_forms_and_preview_even_when_dates_fit(self):
        draft = self.draft_data()
        course = self.course_data()
        preview = self.client.get(self.preview).context["preview_version"]
        first = {**course, "title": self.course.title}
        self.assertEqual(self.client.post(self.edit_course, first).status_code, 302)
        page = self.client.post(self.edit_course, course)
        self.assertContains(page, "Сейчас сохранено")
        self.assertContains(page, "Изменённый курс")
        self.course.refresh_from_db()
        self.assertEqual(self.course.title, "Курс")
        self.assertEqual(self.course.end_date, DAY + timedelta(days=3))
        page = self.client.post(self.edit, draft)
        self.assertContains(page, "07.01.2027")
        self.assertContains(page, "Ваши правки не сохранены")
        self.client.post(self.publish, {"preview_version": preview})
        self.assertFalse(self.rx.intakes.exists())
        self.assert_schedule("1 мл", time(8))

    def test_publication_freezes_course_and_draft_and_is_idempotent(self):
        draft = self.draft_data()
        course = self.course_data()
        version = self.client.get(self.preview).context["preview_version"]
        for _ in range(2):
            self.assertRedirects(
                self.client.post(self.publish, {"preview_version": version}), self.preview
            )
        page = self.client.post(self.edit, draft)
        self.assertContains(page, "Назначение уже опубликовано")
        self.assertNotContains(page, "data-save")
        page = self.client.post(self.edit_course, course)
        self.assertContains(page, "Сейчас сохранено")
        self.assertContains(page, 'value="2027-01-07"')
        self.course.refresh_from_db()
        self.assertEqual(self.course.title, "Курс")
        self.assertEqual(self.course.end_date, DAY + timedelta(days=6))
        self.assert_schedule("1 мл", time(8))
        self.assertIsNotNone(self.rx.published_at)
        self.assertEqual(self.rx.intakes.get().planned_at, schedule.wall_time(DAY, time(8)))

    def test_creation_edit_and_publication_tokens_are_distinct(self):
        for name, pk in (("new_rx", self.course.pk), ("new_course", self.pet.pk)):
            form = self.client.get(reverse(name, args=[pk])).context["form"]
            self.assertIn("submission_id", form.fields)
            self.assertNotIn("edit_version", form.fields)
        preview = self.client.get(self.preview).context["preview_version"]
        for url, data in ((self.edit, self.draft_data()), (self.edit_course, self.course_data())):
            version = data.pop("edit_version")
            self.client.post(self.publish, {"preview_version": version})
            for token in (None, "", preview, [version, version]):
                fields = {**data, "preview_version": preview, "submission_id": version}
                if token is not None:
                    fields["edit_version"] = token
                self.assertContains(self.client.post(url, fields), "Ваши правки не сохранены")
        self.client.post(self.publish, {"preview_version": ""})
        self.assertFalse(self.rx.intakes.exists())
        self.assert_schedule("1 мл", time(8))
        self.course.refresh_from_db()
        self.assertEqual(self.course.title, "Курс")

    def test_lost_ownership_after_validation_and_deleted_course(self):
        other = get_user_model().objects.create_user("other")
        course = self.course_data()
        draft = self.draft_data()
        validate = prescriptions.valid_draft

        def transfer(form, slots):
            self.assertTrue(validate(form, slots))
            Pet.objects.filter(pk=self.pet.pk).update(owner=other)
            return True

        with patch.object(prescriptions, "valid_draft", transfer):
            self.assertEqual(self.client.post(self.edit, draft).status_code, 404)
        self.assertEqual(self.client.post(self.edit_course, course).status_code, 404)
        Pet.objects.filter(pk=self.pet.pk).update(owner=self.owner)
        Course.objects.filter(pk=self.course.pk).update(deleted_at=timezone.now())
        self.assertEqual(self.client.post(self.edit, draft).status_code, 404)
        self.assertEqual(self.client.post(self.edit_course, course).status_code, 404)
        self.course.refresh_from_db()
        self.assertIsNotNone(self.course.deleted_at)
        self.assert_schedule("1 мл", time(8))

    def test_failure_after_deletion_rolls_back_fields_and_original_slots(self):
        data = self.draft_data()
        slot = self.rx.slots.get()
        with (
            patch.object(PrescriptionSlot.objects, "bulk_create", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.client.post(self.edit, data)
        self.assert_schedule("1 мл", time(8))
        self.assertEqual(self.rx.slots.get(), slot)
        self.assertRedirects(self.client.post(self.edit, data), self.preview)


class ConcurrentDraftTests(DraftFixture, TransactionTestCase):
    def race(self, first, second):
        barrier = Barrier(2, timeout=10)
        write = schedule.schedule_write

        def start_write():
            connection.ensure_connection()
            barrier.wait()
            return write()

        def run(action):
            try:
                try:
                    saved = action()
                except ValidationError as error:
                    self.assertIn("Проверьте", error.messages[0])
                    saved = False
                return id(connection.connection), saved
            finally:
                connection.close()

        with (
            patch.object(schedule, "schedule_write", start_write),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            left, right = pool.map(run, (first, second))
        self.assertNotEqual(left[0], right[0])
        self.assertCountEqual([left[1], right[1]], [True, False])
        return left[1]

    def editor(self, data):
        def save():
            item = schedule.owned_prescriptions(self.owner).get(pk=self.rx.pk)
            post = RequestFactory().post(self.edit, data).POST
            form = PrescriptionForm(post, instance=item)
            slots = Slots(post, prefix="slots")
            return prescriptions.save_draft(form, slots, self.owner)[1]

        return save

    def test_two_writers_never_mix_dose_and_slots(self):
        first = self.editor(self.draft_data())
        second = self.editor(self.draft_data("3 мл", "17:45"))
        if self.race(first, second):
            self.assert_schedule("2 мл", time(12, 30))
        else:
            self.assert_schedule("3 мл", time(17, 45))

    def test_publish_and_edit_use_the_same_lock(self):
        version = schedule.preview_version(self.rx)

        def publish():
            return schedule.publish(self.rx.pk, user=self.owner, expected_version=version)

        if self.race(self.editor(self.draft_data()), publish):
            self.assert_schedule("2 мл", time(12, 30))
            self.assertIsNone(self.rx.published_at)
            self.assertFalse(self.rx.intakes.exists())
            with self.assertRaises(ValidationError):
                publish()
        else:
            self.assert_schedule("1 мл", time(8))
            self.assertIsNotNone(self.rx.published_at)
            self.assertEqual(self.rx.intakes.get().planned_at, schedule.wall_time(DAY, time(8)))
            self.assertFalse(publish())
