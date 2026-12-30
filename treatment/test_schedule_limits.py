from datetime import date, time, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from pets.models import Pet
from reminders.models import Reminder

from .models import Course, Intake, Prescription
from .services import schedule


@override_settings(MAX_INTAKES_PER_PRESCRIPTION=26)
class ScheduleLimitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user("owner")
        pet = Pet.objects.create(owner=cls.owner, name="Ириска", species="cat")
        cls.course = Course.objects.create(
            pet=pet, title="Курс", start_date=date(2026, 12, 30), end_date=date(2096, 12, 31)
        )

    def setUp(self):
        self.client.force_login(self.owner)

    def draft(self, hour):
        return self.client.post(
            reverse("new_rx", args=[self.course.pk]),
            {
                "submission_id": uuid4(),
                "medicine_name": f"Пример {hour}",
                "dose_text": "1",
                "schedule": "hours",
                "interval": 1,
                "start_date": "2027-01-31",
                "end_date": "2027-02-01",
                "slots-TOTAL_FORMS": 1,
                "slots-INITIAL_FORMS": 0,
                "slots-0-weekday": -1,
                "slots-0-local_time": f"{hour}:00",
            },
            follow=True,
        )

    def assert_unpublished(self, rx):
        rx.refresh_from_db()
        self.assertIsNone(rx.published_at)
        self.assertFalse(rx.intakes.exists())
        self.assertFalse(Reminder.objects.exists())

    def test_hourly_limit_across_month_end_includes_the_last_day(self):
        for hour, count in [(23, 25), (22, 26)]:
            with self.subTest(count=count):
                page = self.draft(hour)
                self.assertContains(page, f"Приёмов по графику — {count}")
                rx = page.context["rx"]
                schedule.publish(
                    rx.pk, user=self.owner, expected_version=page.context["preview_version"]
                )
                self.assertEqual(rx.intakes.count(), count)
                self.assertEqual(
                    rx.intakes.last().planned_at,
                    schedule.midnight(rx.end_date) + timedelta(hours=23),
                )

    def test_one_over_limit_rejected_before_saving_or_generating(self):
        with patch.object(schedule, "planned_events") as generate:
            page = self.draft(21)
            generate.assert_not_called()
        self.assertContains(page, "Приёмов по графику — 27")
        self.assertContains(page, "До 26 приёмов на одно назначение.")
        self.assertContains(page, "Максимум на одно назначение — 26")
        self.assertContains(page, "Последний день входит в график")
        self.assertFalse(self.course.prescriptions.exists())

    def test_lowered_limit_blocks_existing_draft_and_direct_post(self):
        page = self.draft(22)
        rx = page.context["rx"]
        version = page.context["preview_version"]
        with (
            self.settings(MAX_INTAKES_PER_PRESCRIPTION=25),
            patch.object(schedule, "planned_events") as generate,
            patch.object(Intake.objects, "bulk_create") as insert,
        ):
            preview = self.client.get(reverse("rx", args=[rx.pk]))
            self.assertContains(preview, "Максимум на одно назначение — 25")
            self.assertContains(preview, reverse("edit_rx", args=[rx.pk]))
            self.assertNotContains(preview, "Опубликовать график")
            response = self.client.post(
                reverse("publish", args=[rx.pk]), {"preview_version": version}
            )
            self.assertRedirects(response, reverse("rx", args=[rx.pk]))
            with self.assertRaisesMessage(ValidationError, "Максимум на одно назначение — 25"):
                schedule.publish(rx.pk, user=self.owner, expected_version=version)
            generate.assert_not_called()
            insert.assert_not_called()
        self.assert_unpublished(rx)

    def test_audited_count_stops_publication_without_recalculating_the_range(self):
        rx = self.course.prescriptions.create(
            start_date=self.course.start_date,
            end_date=self.course.end_date,
            schedule=Prescription.Schedule.HOURS,
            interval=1,
        )
        rx.slots.create(weekday=rx.start_date.weekday(), local_time=time.min)
        with (
            patch.object(schedule, "summary", return_value={"count": 613_680}),
            patch.object(schedule, "planned_events") as generate,
            self.assertRaisesMessage(ValidationError, "613680"),
        ):
            schedule.publish(rx.pk, user=self.owner, expected_version=schedule.preview_version(rx))
        generate.assert_not_called()
        self.assert_unpublished(rx)

    def test_no_matching_weekday(self):
        day = self.course.start_date
        rx = self.course.prescriptions.create(start_date=day, end_date=day)
        rx.slots.create(weekday=(day.weekday() + 1) % 7, local_time=time(10))
        page = self.client.get(reverse("rx", args=[rx.pk]))
        self.assertContains(page, "нет приёмов")
        self.assertNotContains(page, "Опубликовать график")
        with self.assertRaisesMessage(ValidationError, "нет приёмов"):
            schedule.publish(rx.pk, user=self.owner, expected_version=schedule.preview_version(rx))
        self.assert_unpublished(rx)

    @override_settings(MAX_INTAKES_PER_PRESCRIPTION=501)
    def test_count_mismatch_prevents_even_the_first_batch(self):
        start = self.course.start_date
        rx = self.course.prescriptions.create(
            start_date=start, end_date=start + timedelta(days=500), schedule="daily"
        )
        rx.slots.create(weekday=0, local_time=time.min)
        first = schedule.midnight(start)
        for count in (500, 502):
            events = (first + timedelta(days=i) for i in range(count))
            with (
                self.subTest(count=count),
                patch.object(schedule, "planned_events", return_value=events),
                patch.object(
                    Intake.objects, "bulk_create", wraps=Intake.objects.bulk_create
                ) as insert,
            ):
                with self.assertRaisesMessage(ValidationError, "не совпало"):
                    schedule.publish(
                        rx.pk, user=self.owner, expected_version=schedule.preview_version(rx)
                    )
                insert.assert_not_called()
                self.assert_unpublished(rx)
