import csv
from datetime import date, time, timedelta
from decimal import Decimal
from html import escape
from io import BytesIO, StringIO
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from lxml import html

from medications.models import Medication
from pets.models import Observation, Pet, PetAccess

from .models import Course, Intake, IntakeCorrection, Prescription, PrescriptionSlot
from .services import schedule
from .services.reporting import (
    build_report,
    build_timeline,
    calculate_adherence,
    calculate_delays,
    calculate_weight_change,
)

User = get_user_model()
DAY = date(2025, 1, 6)
AT = schedule.midnight(DAY)
NOW = AT + timedelta(hours=12)


class ScheduleSummaryTests(SimpleTestCase):
    def test_preview_matches_events_across_partial_weeks(self):
        slots = [(0, time(9)), (2, time(15)), (2, time(8)), (4, time(10))]
        for start_offset, end_offset in ((2, 9), (3, 3), (4, 4)):
            with self.subTest(start_offset=start_offset, end_offset=end_offset):
                start, end = (DAY + timedelta(days=d) for d in (start_offset, end_offset))
                rx = Prescription(start_date=start, end_date=end)
                planned = list(schedule.events(start, end, slots))
                with patch.object(schedule, "slot_pairs", return_value=slots):
                    self.assertEqual(
                        schedule.summary(rx),
                        {
                            "count": len(planned),
                            "first": planned[0] if planned else None,
                            "last": planned[-1] if planned else None,
                        },
                    )

    def test_preview_counts_long_weekly_schedule(self):
        weeks = 400_000
        end = DAY + timedelta(weeks=weeks)
        rx = Prescription(start_date=DAY, end_date=end)
        with patch.object(schedule, "slot_pairs", return_value=[(0, time(8)), (0, time(20))]):
            self.assertEqual(
                schedule.summary(rx),
                {
                    "count": 2 * (weeks + 1),
                    "first": AT + timedelta(hours=8),
                    "last": schedule.midnight(end) + timedelta(hours=20),
                },
            )


class ReportCalculationTests(SimpleTestCase):
    def test_adherence_includes_due_and_skipped_intakes(self):
        daily = [
            {"taken": 2, "skipped": 1, "due": 0},
            {"taken": 0, "skipped": 0, "due": 1},
        ]
        result = calculate_adherence(daily)
        self.assertEqual(result["counts"], {"taken": 2, "skipped": 1, "due": 1})
        self.assertEqual((result["total"], result["percent"]), (4, 50.0))
        self.assertEqual(calculate_adherence(daily[:1])["percent"], 66.7)
        self.assertIsNone(calculate_adherence([])["percent"])

    def test_median_uses_only_positive_delays_in_minutes(self):
        deviations = [timedelta(seconds=s) for s in (-120, 0, 60, 90, 150, 3600)]
        self.assertEqual(calculate_delays(deviations), 2.0)
        self.assertIsNone(calculate_delays(deviations[:2]))

    def test_weight_change_uses_first_and_last_measurements(self):
        notes = [
            Observation(weight_kg=weight)
            for weight in (None, Decimal("4.210"), None, Decimal("4.105"), None)
        ]
        self.assertEqual(calculate_weight_change(notes), Decimal("-0.105"))
        self.assertIsNone(calculate_weight_change(notes[:3]))

    def test_timeline_preserves_early_intakes_and_local_dates(self):
        row = Intake(planned_at=AT, actual_at=AT - timedelta(minutes=5), status="taken")
        notes = [Observation(observed_at=AT + timedelta(minutes=m)) for m in (-1, 1)]
        timeline = build_timeline([row], notes)
        self.assertEqual([day for day, _ in timeline], [DAY - timedelta(days=1), DAY])
        items = timeline[1][1]
        self.assertEqual(items[0]["delay"], -5)
        self.assertEqual(items[1]["note"], notes[1])


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class FamilyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner, cls.family, cls.other = [
            User.objects.create_user(n) for n in ("owner", "family", "outsider")
        ]
        cls.pet = Pet.objects.create(owner=cls.owner, name="Ириска", species="cat")
        cls.access = PetAccess.objects.create(pet=cls.pet, user=cls.family)
        cls.c = Course.objects.create(
            pet=cls.pet, title="Курс", start_date=DAY, end_date=DAY + timedelta(days=7)
        )
        cls.rx = Prescription.objects.create(
            course=cls.c,
            medicine_name="Пример",
            dose_text="1 порция",
            start_date=DAY,
            end_date=cls.c.end_date,
        )
        for hour in (8, 20):
            PrescriptionSlot.objects.create(prescription=cls.rx, weekday=0, local_time=time(hour))

    def setUp(self):
        clock = patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.client.force_login(self.owner)

    def publish_draft(self, rx):
        schedule.publish(rx.pk, user=self.owner, expected_version=schedule.preview_version(rx))

    def publish(self):
        self.publish_draft(self.rx)
        return self.rx.intakes.first()

    def preview_data(self, rx):
        page = self.client.get(reverse("rx", args=[rx.pk]))
        version = page.context["preview_version"]
        self.assertContains(page, f'name="preview_version" value="{version}"')
        return {"preview_version": version}

    def edit_version(self, url):
        page = self.client.get(url)
        version = page.context["form"]["edit_version"].value()
        self.assertContains(page, f'name="edit_version" value="{version}"')
        return version

    def draft_data(self, **updates):
        return {
            "submission_id": uuid4(),
            "medicine_name": "Новое",
            "dose_text": "по записи врача",
            "start_date": DAY,
            "end_date": self.c.end_date,
            "slots-TOTAL_FORMS": 1,
            "slots-INITIAL_FORMS": 0,
            "slots-0-weekday": -1,
            "slots-0-local_time": "09:00",
            **updates,
        }

    def test_catalog_choice_preserves_dose_history_and_access(self):
        item = Medication.objects.create(
            external_uuid=uuid4(), name="Каталог", strength="Не доза", species=["кошки"]
        )
        url = reverse("new_rx", args=[self.c.pk])
        from medications.presentation import summary

        data = self.draft_data(
            medication=item.pk,
            release_version=summary(item, "cat")["version"],
            medicine_name="Подмена",
        )
        for user in (self.other, self.family):
            self.client.force_login(user)
            self.assertEqual(self.client.post(url, data).status_code, 404)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(url), 'id="id_medication"')
        for _ in range(2):
            self.assertEqual(self.client.post(url, data).status_code, 302)
        rx = Prescription.objects.get(medication=item)
        self.assertEqual(rx.medicine_name, "Каталог")
        self.assertEqual(rx.dose_text, data["dose_text"])
        self.assertEqual(rx.slots.count(), 7)
        item.name = "Новое название"
        item.save()
        data["slots-INITIAL_FORMS"] = 1
        edit = reverse("edit_rx", args=[rx.pk])
        data["edit_version"] = self.edit_version(edit)
        self.assertContains(self.client.post(edit, data), "Карточка изменилась")
        data["release_version"] = summary(item, "cat")["version"]
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        rx.refresh_from_db()
        self.assertEqual(rx.medicine_name, "Новое название")
        self.assertEqual(rx.dose_text, data["dose_text"])
        pet_url = reverse("pet", args=[self.pet.pk])
        self.client.force_login(self.family)
        self.assertNotContains(self.client.get(pet_url), reverse("rx", args=[rx.pk]))
        self.assertEqual(self.client.get(reverse("rx", args=[rx.pk])).status_code, 404)
        self.publish_draft(rx)
        response = self.client.get(pet_url)
        self.assertContains(response, reverse("medication", args=[item.pk]))
        self.assertContains(response, data["dose_text"])
        self.assertEqual(len(response.context["medication_groups"]["Действующие"]), 1)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(pet_url).status_code, 404)
        self.assertEqual(self.client.get(reverse("rx", args=[rx.pk])).status_code, 404)
        item.delete()
        rx.refresh_from_db()
        self.assertIsNone(rx.medication_id)
        self.assertEqual(rx.medicine_name, "Новое название")
        self.assertEqual(rx.intakes.count(), 8)

    def test_release_changes_block_save_and_publication(self):
        item = Medication.objects.create(
            external_uuid=uuid4(),
            name="Вариант",
            strength="5 мг",
            package="20 таблеток",
            number="Р-5",
        )
        url = reverse("new_rx", args=[self.c.pk])

        def choice():
            return self.client.get(reverse("medication_search"), {"q": "Вариант"}).json()[
                "results"
            ][0]["version"]

        data = self.draft_data(medication=item.pk, release_version=choice())
        item.strength = "10 мг"
        item.save()
        response = self.client.post(url, data)
        for label in ("5 мг", "10 мг", "20 таблеток"):
            self.assertContains(response, label)
        self.assertFalse(Prescription.objects.filter(medication=item).exists())
        data["release_version"] = choice()
        self.assertEqual(self.client.post(url, data).status_code, 302)
        draft = Prescription.objects.get(medication=item)
        edit = reverse("edit_rx", args=[draft.pk])
        self.assertContains(self.client.get(edit), "20 таблеток")
        self.assertContains(
            self.client.post(
                edit, {**data, "edit_version": self.edit_version(edit), "dose_text": ""}
            ),
            "20 таблеток",
        )
        version = schedule.preview_version(draft)
        item.package = "40 таблеток"
        item.status = "Отменена"
        item.save()
        self.assertContains(self.client.get(reverse("rx", args=[draft.pk])), "40 таблеток")
        with self.assertRaisesRegex(ValidationError, "Карточка изменилась"):
            schedule.publish(draft.pk, user=self.owner, expected_version=version)
        self.assertFalse(draft.intakes.exists())
        self.assertEqual(draft.release_snapshot["package"], "20 таблеток")
        self.assertEqual(draft.dose_text, data["dose_text"])

    def test_pet_medication_groups_follow_dates_and_closure(self):
        self.publish()
        url = reverse("pet", args=[self.pet.pk])

        def group(title):
            return self.client.get(url).context["medication_groups"][title]

        with patch("django.utils.timezone.localdate", return_value=DAY - timedelta(days=1)):
            self.assertEqual(group("Предстоящие"), [self.rx])
        with patch("django.utils.timezone.localdate", return_value=DAY + timedelta(days=8)):
            self.assertEqual(group("Завершённые"), [self.rx])
        schedule.close(self.rx.pk)
        self.assertEqual(group("Завершённые")[0].scheduled, 1)
        self.assertEqual(group("Действующие"), [])

    def test_manual_name_and_invalid_catalog_choice(self):
        url = reverse("new_rx", args=[self.c.pk])
        for data in (self.draft_data(medication=999), self.draft_data(medicine_name="")):
            self.assertEqual(self.client.post(url, data).status_code, 200)
        self.assertEqual(
            self.client.post(url, self.draft_data(medicine_name="Вручную")).status_code, 302
        )
        self.assertIsNone(Prescription.objects.get(medicine_name="Вручную").medication_id)

    def test_inclusive_mondays_and_two_times(self):
        self.publish()
        self.assertEqual(
            list(self.rx.intakes.values_list("planned_at", flat=True)),
            [AT + timedelta(days=d, hours=h) for d in (0, 7) for h in (8, 20)],
        )
        self.assertEqual(schedule.summary(self.rx)["count"], 4)

    def test_new_daily_draft_preview_and_publication(self):
        url = reverse("new_rx", args=[self.c.pk])
        self.assertContains(self.client.get(url), "Добавить время")
        r = self.client.post(url, self.draft_data(), follow=True)
        self.assertContains(r, "Приёмов по графику — 8")
        rx = Prescription.objects.get(medicine_name="Новое")
        self.assertEqual(rx.slots.count(), 7)
        self.assertFalse(rx.intakes.exists())
        self.client.post(reverse("publish", args=[rx.pk]), self.preview_data(rx))
        self.assertEqual(rx.intakes.count(), 8)
        self.assertEqual(self.client.get(reverse("edit_rx", args=[rx.pk])).status_code, 404)

    def test_schedules_preview_and_publish_exact_times(self):
        for kind, options, expected in [
            ("daily", {}, range(9, 192, 24)),
            ("alternate", {}, range(9, 192, 48)),
            ("days", {"interval": 3}, [9, 81, 153]),
            ("hours", {"interval": 7}, range(9, 192, 7)),
            ("cycle", {"active_days": 2, "break_days": 3}, [9, 33, 129, 153]),
            ("once", {"end_date": ""}, [9]),
            (
                "split",
                {
                    "slots-TOTAL_FORMS": 2,
                    "slots-0-weekday": -2,
                    "slots-1-weekday": -3,
                    "slots-1-local_time": "11:00",
                },
                [9, 33, 57, 81, 105, 131, 155, 177],
            ),
        ]:
            with self.subTest(schedule=kind):
                data = self.draft_data(schedule=kind, medicine_name=kind, **options)
                page = self.client.post(reverse("new_rx", args=[self.c.pk]), data, follow=True)
                rx = self.c.prescriptions.get(medicine_name=kind)
                expected_times = [AT + timedelta(hours=h) for h in expected]
                self.assertEqual(
                    page.context["preview"],
                    {
                        "first": expected_times[0],
                        "last": expected_times[-1],
                        "count": len(expected_times),
                    },
                )
                edit = self.client.get(reverse("edit_rx", args=[rx.pk]))
                self.assertEqual(edit.context["form"]["schedule"].value(), kind)
                self.assertEqual(len(edit.context["slots"]), 2 if kind == "split" else 1)
                schedule.publish(
                    rx.pk, user=self.owner, expected_version=page.context["preview_version"]
                )
                self.assertEqual(
                    list(rx.intakes.values_list("planned_at", flat=True)), expected_times
                )
                if kind == "once":
                    self.assertEqual(rx.start_date, rx.end_date)

    def test_single_draft_keeps_paused_rows_on_error_but_publishes_only_active_time(self):
        url = reverse("new_rx", args=[self.c.pk])
        data = self.draft_data(
            schedule="once",
            medicine_name="",
            **{
                "slots-TOTAL_FORMS": 3,
                "slots-0-weekly_day": "1",
                "slots-1-weekday": -1,
                "slots-1-local_time": "21:04",
                "slots-1-DELETE": "on",
                "slots-1-paused": "1",
                "slots-1-weekly_day": "4",
                "slots-2-weekday": 3,
                "slots-2-local_time": "12:00",
                "slots-2-DELETE": "on",
            },
        )
        page = self.client.post(url, data)
        self.assertTrue(page.context["form"].has_error("medicine_name"))
        for key in ("0-weekly_day", "1-weekly_day", "1-paused", "1-local_time"):
            self.assertContains(page, f'name="slots-{key}" value="{data["slots-" + key]}"')
        self.assertNotContains(page, 'name="slots-2-paused" value="1"')
        data["medicine_name"] = "Разовое"
        self.assertEqual(self.client.post(url, data).status_code, 302)
        rx = self.c.prescriptions.get(schedule="once")
        self.publish_draft(rx)
        self.assertEqual(rx.intakes.get().planned_at, AT + timedelta(hours=9))

    def test_equal_split_times_and_incomplete_cycle_match_preview_after_edit(self):
        for kind, fields, days in [
            (
                "split",
                {
                    "slots-TOTAL_FORMS": 2,
                    "slots-0-weekday": -2,
                    "slots-1-weekday": -3,
                    "slots-1-local_time": "09:00",
                },
                range(8),
            ),
            ("cycle", {"active_days": 3, "break_days": 3}, [0, 1, 2, 6, 7]),
        ]:
            with self.subTest(kind=kind):
                data = self.draft_data(schedule=kind, medicine_name=kind, **fields)
                self.client.post(reverse("new_rx", args=[self.c.pk]), data)
                rx = self.c.prescriptions.get(schedule=kind)
                edit = self.client.get(reverse("edit_rx", args=[rx.pk]))
                self.assertEqual(len(edit.context["slots"]), 2 if kind == "split" else 1)
                expected = [AT + timedelta(days=d, hours=9) for d in days]
                self.assertEqual(
                    schedule.summary(rx),
                    {
                        "first": expected[0],
                        "last": expected[-1],
                        "count": len(expected),
                    },
                )
                self.publish_draft(rx)
                self.assertEqual(list(rx.intakes.values_list("planned_at", flat=True)), expected)

    def test_schedule_rejects_incomplete_intervals_and_stale_preview(self):
        url = reverse("new_rx", args=[self.c.pk])
        for kind, changes in [
            ("days", {"interval": 0}),
            ("hours", {}),
            ("cycle", {"active_days": 2}),
            ("split", {}),
            (
                "once",
                {
                    "slots-TOTAL_FORMS": 2,
                    "slots-1-local_time": "15:00",
                    "slots-1-weekday": -1,
                },
            ),
        ]:
            response = self.client.post(url, self.draft_data(schedule=kind, **changes))
            self.assertEqual(response.status_code, 200)
            self.assertIn("form", response.context)
            self.assertTrue(response.context["form"].errors)
        self.client.post(url, self.draft_data(schedule="days", interval=3))
        rx = self.c.prescriptions.get(schedule="days")
        version = schedule.preview_version(rx)
        rx.interval = 2
        rx.save()
        with self.assertRaises(ValidationError):
            schedule.publish(rx.pk, user=self.owner, expected_version=version)
        self.assertFalse(rx.intakes.exists())

    def test_duplicate_course_submission_keeps_one_course(self):
        url = reverse("new_course", args=[self.pet.pk])
        data = {
            "submission_id": self.client.get(url).context["form"]["submission_id"].value(),
            "title": "Новый курс",
            "start_date": DAY,
            "end_date": DAY,
        }
        for _ in range(2):
            self.assertRedirects(self.client.post(url, data), reverse("pet", args=[self.pet.pk]))
        self.assertEqual(self.pet.courses.filter(title="Новый курс").count(), 1)

    def test_repeated_draft_submission_preserves_slots_and_later_edits(self):
        url = reverse("new_rx", args=[self.c.pk])
        data = self.draft_data(
            submission_id=self.client.get(url).context["form"]["submission_id"].value()
        )
        first = self.client.post(url, data)
        rx = self.c.prescriptions.get(medicine_name="Новое")
        original_slots = list(rx.slots.values_list("pk", flat=True))
        self.assertRedirects(self.client.post(url, data), first.url)
        self.assertEqual(list(rx.slots.values_list("pk", flat=True)), original_slots)

        edit = reverse("edit_rx", args=[rx.pk])
        data["edit_version"] = self.edit_version(edit)
        self.assertRedirects(
            self.client.post(edit, {**data, "slots-0-local_time": "12:00"}), first.url
        )
        self.publish_draft(rx)
        self.assertRedirects(self.client.post(url, data), first.url)
        self.assertEqual(self.c.prescriptions.filter(medicine_name="Новое").count(), 1)
        self.assertEqual(rx.slots.filter(local_time=time(12)).count(), 7)
        self.assertEqual(rx.intakes.count(), 8)

    def test_failed_slots_save_rolls_back_draft_and_allows_retry(self):
        url = reverse("new_rx", args=[self.c.pk])
        data = self.draft_data()
        with (
            patch.object(PrescriptionSlot.objects, "bulk_create", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.client.post(url, data)
        self.assertFalse(self.c.prescriptions.filter(medicine_name="Новое").exists())
        self.client.post(url, data)
        self.assertEqual(self.c.prescriptions.get(medicine_name="Новое").slots.count(), 7)

    def test_bad_draft_dates_duplicates_and_empty_schedule(self):
        for changes, msg in [
            ({"end_date": DAY - timedelta(days=1)}, "Проверьте даты"),
            ({"start_date": DAY - timedelta(days=1)}, "входить в период курса"),
            (
                {"slots-TOTAL_FORMS": 2, "slots-1-weekday": 0, "slots-1-local_time": "09:00"},
                "повторяется",
            ),
            ({"end_date": DAY, "slots-0-weekday": 1}, "нет выбранных дней"),
            ({"slots-TOTAL_FORMS": 0}, "Добавьте хотя бы одно время приёма"),
        ]:
            with self.subTest(changes=changes):
                r = self.client.post(
                    reverse("new_rx", args=[self.c.pk]), self.draft_data(**changes)
                )
                self.assertContains(r, msg)
        self.assertEqual(Prescription.objects.count(), 1)

    def test_publication_requires_the_current_preview(self):
        url = reverse("publish", args=[self.rx.pk])
        edit = reverse("edit_rx", args=[self.rx.pk])
        fields = self.draft_data(edit_version=self.edit_version(edit), **{"slots-INITIAL_FORMS": 1})
        self.assertEqual(self.client.post(edit, fields).status_code, 302)
        first = self.preview_data(self.rx)
        fields["dose_text"] = "Другая доза"
        fields["edit_version"] = self.edit_version(edit)
        self.assertEqual(self.client.post(edit, fields).status_code, 302)
        second = self.preview_data(self.rx)
        self.assertNotEqual(first, second)
        fields["edit_version"] = self.edit_version(edit)
        self.assertEqual(
            self.client.post(edit, {**fields, "slots-0-local_time": "12:00"}).status_code, 302
        )
        for stale in ({}, first, second):
            page = self.client.post(url, stale, follow=True)
            self.assertContains(page, "Проверьте назначение ещё раз")
            self.assertContains(page, "Другая доза")
            self.assertFalse(self.rx.intakes.exists())
        current = self.preview_data(self.rx)
        for _ in range(2):
            self.assertRedirects(self.client.post(url, current), reverse("rx", args=[self.rx.pk]))
        self.assertEqual(self.rx.intakes.count(), 8)
        self.assertEqual(self.rx.intakes.first().planned_at, AT + timedelta(hours=12))

    def test_publication_rolls_back_if_final_save_fails(self):
        with (
            patch.object(Prescription, "save", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.publish()
        self.assertFalse(self.rx.intakes.exists())

    def test_publication_requires_events_from_current_slots(self):
        self.rx.slots.all().delete()
        existing = Intake.objects.create(prescription=self.rx, planned_at=AT)
        with self.assertRaisesMessage(ValidationError, "В выбранные даты нет приёмов."):
            self.publish_draft(self.rx)
        self.rx.refresh_from_db()
        self.assertIsNone(self.rx.published_at)
        self.assertQuerySetEqual(self.rx.intakes.all(), [existing])

    def test_draft_rejects_missing_and_ambiguous_local_times(self):
        for day, hour in ((date(2011, 3, 27), "02:15"), (date(2014, 10, 26), "01:15")):
            with self.subTest(day=day):
                course = self.pet.courses.create(title="Архив", start_date=day, end_date=day)
                url = reverse("new_rx", args=[course.pk])
                fields = self.draft_data(start_date=day, end_date=day)
                page = self.client.post(url, {**fields, "slots-0-local_time": hour})
                self.assertContains(page, f"{day:%d.%m.%Y} {hour}")
                self.assertFalse(course.prescriptions.exists())
                self.assertEqual(self.client.post(url, fields).status_code, 302)

    def test_clock_change_later_in_a_schedule_rolls_back_publication(self):
        end = date(2011, 3, 27)
        start = end - timedelta(days=100)
        course = self.pet.courses.create(title="Архив", start_date=start, end_date=end)
        rx = course.prescriptions.create(
            medicine_name="Тест", dose_text="1", start_date=start, end_date=end
        )
        for weekday in range(7):
            for hour in (2, 3, 4, 5, 6):
                rx.slots.create(weekday=weekday, local_time=time(hour, 15))

        page = self.client.get(reverse("rx", args=[rx.pk]))
        self.assertNotContains(page, "Опубликовать график")
        self.assertContains(page, "27.03.2011 02:15")
        page = self.client.post(reverse("publish", args=[rx.pk]), follow=True)
        self.assertContains(page, "27.03.2011 02:15")
        rx.refresh_from_db()
        self.assertIsNone(rx.published_at)
        self.assertFalse(rx.intakes.exists())
        rx.slots.filter(local_time=time(2, 15)).delete()
        self.publish_draft(rx)
        self.assertEqual(rx.intakes.count(), 101 * 4)

    def test_unique_database_keys(self):
        row = self.publish()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Intake.objects.create(prescription=self.rx, planned_at=row.planned_at)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PetAccess.objects.create(pet=self.pet, user=self.family)

    def test_open_intake_sees_family_mark_before_owner_submits(self):
        row = self.publish()
        url = reverse("intake", args=[row.pk])
        family = Client()
        family.force_login(self.family)
        owner_page = self.client.get(url)
        self.assertContains(owner_page, "Сохранить отметку")
        self.assertContains(family.get(url), "Сохранить отметку")
        data = {"status": "taken", "actual_at": "2025-01-06T08:04"}
        self.assertEqual(family.post(url, data).status_code, 302)

        state_url = reverse("intake_state", args=[row.pk])
        self.assertContains(owner_page, state_url)
        version = owner_page.context["snapshot"]["version"]
        response = self.client.get(state_url, headers={"X-Intake-Version": version})
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn("private", response["Cache-Control"])
        result = response.json()
        self.assertNotEqual(result["version"], version)
        self.assertEqual(result["revision"], 0)
        self.assertEqual(result["status"], "taken")
        self.assertEqual(result["marked_by"], "family")
        self.assertEqual(result["actual_at"], "2025-01-06T08:04:00+05:00")
        self.assertEqual(result["marked_at"], NOW.isoformat())
        self.assertFalse(result["can_mark"])
        self.assertTrue(result["can_correct"])
        self.assertNotIn("Сохранить отметку", result["html"])
        self.assertIn("Исправить отметку", result["html"])
        current = self.client.get(state_url, headers={"X-Intake-Version": result["version"]})
        self.assertNotIn("html", current.json())
        self.assertFalse(family.get(state_url).json()["can_correct"])
        self.assertContains(self.client.post(url, {"status": "skipped"}), "уже отмечен")
        row.refresh_from_db()
        self.assertEqual((row.status, row.marked_by), ("taken", self.family))

    def test_state_tracks_skip_correction_and_archive_without_reloading_history(self):
        row = self.publish()
        url = reverse("intake_state", args=[row.pk])
        due = self.client.get(url).json()
        self.assertEqual(due["state"], "due")
        self.assertTrue(due["can_mark"])
        self.assertFalse(due["can_correct"])
        schedule.mark(row.pk, self.family, "skipped")
        skipped = self.client.get(url, headers={"X-Intake-Version": due["version"]}).json()
        self.assertEqual(skipped["status"], "skipped")
        self.assertIsNone(skipped["actual_at"])
        self.assertNotIn("Фактическое время", skipped["html"])
        self.assertTrue(skipped["can_correct"])

        schedule.correct_mark(
            row.pk,
            self.owner,
            revision=0,
            reason="Сверили <дневник>",
            status="taken",
            actual_at=NOW,
        )
        self.client.force_login(self.family)
        corrected = self.client.get(url, headers={"X-Intake-Version": skipped["version"]}).json()
        self.assertEqual((corrected["revision"], corrected["marked_by"]), (1, "owner"))
        self.assertFalse(corrected["can_correct"])
        self.assertIn("Сверили &lt;дневник&gt;", corrected["html"])
        self.assertNotIn("Исправить отметку", corrected["html"])
        headers = {"X-Intake-Version": corrected["version"]}
        # Session, user, time preference and a single joined intake lookup. No form, history or badge queries.
        with self.assertNumQueries(4):
            self.assertNotIn("html", self.client.get(url, headers=headers).json())
        self.c.deleted_at = NOW
        self.c.save(update_fields=["deleted_at"])
        archived = self.client.get(url, headers=headers).json()
        self.assertIn("только для чтения", archived["html"])
        self.client.force_login(self.owner)
        self.assertFalse(self.client.get(url).json()["can_correct"])
        other = self.rx.intakes.last()
        self.assertEqual(self.client.get(reverse("intake_state", args=[other.pk])).status_code, 404)

    def test_state_requires_current_access_and_is_read_only(self):
        row = self.publish()
        url = reverse("intake_state", args=[row.pk])
        self.assertEqual(Client().get(url).status_code, 302)
        self.assertEqual(self.client.post(url, {"status": "skipped"}).status_code, 405)
        self.client.force_login(self.family)
        version = self.client.get(url).json()["version"]
        self.access.delete()
        for user in (self.family, self.other):
            self.client.force_login(user)
            response = self.client.get(url, headers={"X-Intake-Version": version})
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json(), {})
            self.assertIn("no-store", response["Cache-Control"])

    def test_state_updates_when_planned_time_arrives_or_event_is_cancelled(self):
        self.publish()
        row = self.rx.intakes.last()
        url = reverse("intake_state", args=[row.pk])
        future = self.client.get(url).json()
        self.assertFalse(future["can_mark"])
        self.assertEqual(future["state"], "upcoming")
        headers = {"X-Intake-Version": future["version"]}
        with patch("django.utils.timezone.now", return_value=row.planned_at):
            due = self.client.get(url, headers=headers).json()
            self.assertTrue(due["can_mark"])
            self.assertIn("Сохранить отметку", due["html"])
        schedule.close(self.rx.pk)
        cancelled = self.client.get(url, headers=headers).json()
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertNotIn("Сохранить отметку", cancelled["html"])

    def test_first_mark_wins_even_after_republication(self):
        row = self.publish()
        url = reverse("intake", args=[row.pk])
        self.client.force_login(self.family)
        self.assertEqual(
            self.client.post(url, {"status": "taken", "actual_at": "2025-01-06T08:04"}).status_code,
            302,
        )
        self.client.force_login(self.owner)
        r = self.client.post(url, {"status": "skipped"})
        self.assertContains(r, "уже отмечен")
        self.assertContains(r, "family")
        self.assertContains(r, "08:04")
        self.publish()
        row.refresh_from_db()
        self.assertEqual((row.status, row.marked_by, row.marked_at), ("taken", self.family, NOW))
        self.assertEqual(self.rx.intakes.count(), 4)

    def test_owner_corrects_family_mark_and_report_uses_only_latest_result(self):
        row = self.publish()
        schedule.mark(row.pk, self.family, "skipped")
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.owner)
        url = reverse("intake", args=[row.pk])
        edit = reverse("correct_intake", args=[row.pk])
        page = self.client.get(url)
        self.assertContains(page, "Исправить отметку")
        self.assertContains(page, 'name="revision" value="0"')
        data = {
            "revision": 0,
            "status": "taken",
            "actual_at": "2025-01-06T08:12",
            "reason": "  Перепутали приёмы  ",
        }
        self.assertEqual(self.client.post(edit, data).status_code, 403)
        data["csrfmiddlewaretoken"] = page.cookies["csrftoken"].value
        later = NOW + timedelta(minutes=5)
        with patch("django.utils.timezone.now", return_value=later):
            page = self.client.post(edit, data, follow=True)
        self.assertContains(page, "История исправлений")
        self.assertContains(page, 'value="2025-01-06T08:12"')
        change = row.corrections.get()
        self.assertEqual(change.reason, "Перепутали приёмы")
        self.assertEqual((change.previous_status, change.previous_actual_at), ("skipped", None))
        self.assertEqual((change.previous_marked_by, change.previous_marked_at), (self.family, NOW))
        self.assertEqual((change.changed_by, change.changed_at), (self.owner, later))
        row.refresh_from_db()
        self.assertEqual(row.actual_at, row.planned_at + timedelta(minutes=12))
        self.assertEqual((row.marked_by, row.marked_at, row.revision), (self.owner, later, 1))
        self.assertEqual((change.status, change.actual_at), ("taken", row.actual_at))
        report = build_report(self.pet, DAY, DAY)
        self.assertEqual((report["total"], report["percent"], report["delay"]), (1, 100, 12))
        self.assertEqual(self.client.get("/").context["taken"], 1)
        self.assertContains(self.client.get(reverse("report", args=[self.pet.pk])), "Исправлено")
        printed = self.client.get(reverse("print_report", args=[self.pet.pk]))
        self.assertContains(printed, "08:12")
        self.assertNotContains(printed, change.reason)

    def test_time_correction_and_skip_preserve_both_versions_and_reject_stale_forms(self):
        row = self.publish()
        original = row.planned_at + timedelta(seconds=42)
        schedule.mark(row.pk, self.owner, "taken", original)
        url = reverse("correct_intake", args=[row.pk])
        data = {
            "revision": 0,
            "status": "taken",
            "actual_at": "2025-01-06T08:00",
            "reason": "Время",
        }
        self.assertContains(self.client.post(url, data), "Измените результат")
        data["actual_at"] = "2025-01-06T08:30"
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(build_report(self.pet, DAY, DAY)["delay"], 30)
        skip = {"revision": 0, "status": "skipped", "reason": "Ошибка"}
        self.assertContains(self.client.post(url, skip, follow=True), "уже изменилась")
        self.assertEqual(row.corrections.count(), 1)
        skip["revision"] = 1
        self.client.post(url, skip)
        self.client.post(url, skip)
        self.client.post(reverse("intake", args=[row.pk]), data)
        row.refresh_from_db()
        self.assertEqual((row.status, row.revision, row.actual_at), ("skipped", 2, None))
        last, first = row.corrections.all()
        self.assertEqual(first.previous_actual_at, original)
        self.assertEqual(first.actual_at, last.previous_actual_at)
        self.assertEqual(last.previous_marked_at, first.changed_at)
        report = build_report(self.pet, DAY, DAY)
        self.assertEqual((report["total"], report["percent"], report["delay"]), (1, 0, None))

    def test_correction_requires_valid_result_time_reason_and_revision(self):
        row = self.publish()
        schedule.mark(row.pk, self.family, "skipped")
        url = reverse("correct_intake", args=[row.pk])
        data = {
            "revision": 0,
            "status": "taken",
            "actual_at": "2025-01-06T08:05",
            "reason": "Время",
        }
        for field, value in [
            ("reason", "  "),
            ("reason", "я" * 501),
            ("status", "planned"),
            ("status", "cancelled"),
            ("actual_at", ""),
            ("actual_at", "2025-01-06T12:01"),
            ("revision", ""),
        ]:
            with self.subTest(field=field, value=value):
                page = self.client.post(url, {**data, field: value})
                self.assertIn(field, page.context["correction"].errors)
                self.assertContains(page, "<details open>")
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertFalse(row.corrections.exists())
        row.refresh_from_db()
        self.assertEqual((row.status, row.marked_by), ("skipped", self.family))

    def test_correction_log_and_owner_permissions_follow_pet_access(self):
        row = self.publish()
        url = reverse("intake", args=[row.pk])
        edit = reverse("correct_intake", args=[row.pk])
        log = reverse("correction_log", args=[self.pet.pk])
        self.assertContains(self.client.get(reverse("pet", args=[self.pet.pk])), log)
        self.assertContains(self.client.get(log), "пока не исправляли")
        schedule.mark(row.pk, self.family, "taken", NOW)
        data = {"revision": 0, "status": "skipped", "reason": "Сверили <дневник>"}
        self.client.force_login(self.family)
        self.assertNotContains(self.client.get(url), "Исправить отметку")
        self.assertEqual(self.client.post(edit, data).status_code, 404)
        self.assertFalse(schedule.correct_mark(row.pk, self.family, **data))
        self.assertTrue(schedule.correct_mark(row.pk, self.owner, **data))
        for path in (url, log):
            self.assertContains(self.client.get(path), escape(data["reason"]))
        self.access.delete()
        for user in (self.family, self.other):
            self.client.force_login(user)
            self.assertEqual(self.client.get(log).status_code, 404)
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.client.post(edit, data).status_code, 404)
        self.pet.delete()
        self.assertFalse(IntakeCorrection.objects.exists())

    def test_unmarked_future_and_cancelled_intakes_cannot_be_corrected(self):
        row = self.publish()
        future = self.rx.intakes.last()
        data = {"revision": 0, "status": "skipped", "reason": "Ошибка"}
        for event in (row, future):
            url = reverse("correct_intake", args=[event.pk])
            self.assertEqual(self.client.post(url, data).status_code, 404)
        schedule.close(self.rx.pk)
        self.assertFalse(schedule.correct_mark(future.pk, self.owner, **data))
        self.assertFalse(IntakeCorrection.objects.exists())

    def test_correction_and_history_are_saved_atomically(self):
        row = self.publish()
        schedule.mark(row.pk, self.family, "taken", NOW)
        with (
            patch.object(Intake, "save", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            schedule.correct_mark(row.pk, self.owner, revision=0, reason="Ошибка", status="skipped")
        row.refresh_from_db()
        self.assertEqual((row.status, row.revision), ("taken", 0))
        self.assertFalse(row.corrections.exists())

    def test_undo_taken_keeps_history_and_refreshes_open_tabs(self):
        row = self.publish()
        schedule.mark(row.pk, self.family, "taken", row.planned_at)
        detail = reverse("intake", args=[row.pk])
        undo = reverse("undo_intake", args=[row.pk])
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        page = client.get(detail)
        self.assertContains(page, undo)
        version = page.context["snapshot"]["version"]
        data = {"revision": 0, "reason": "  Перепутали <приёмы>  ", "confirm": "on"}
        self.assertEqual(client.get(undo).status_code, 405)
        self.assertEqual(client.post(undo, data).status_code, 403)
        data["csrfmiddlewaretoken"] = page.cookies["csrftoken"].value
        later = NOW + timedelta(minutes=3)
        with patch("django.utils.timezone.now", return_value=later):
            self.assertEqual(client.post(undo, data).status_code, 302)
        row.refresh_from_db()
        self.assertEqual((row.status, row.revision, row.state), ("planned", 1, "due"))
        self.assertEqual((row.actual_at, row.marked_at, row.marked_by), (None, None, None))
        change = row.corrections.get()
        change.full_clean()
        self.assertEqual(
            (change.previous_status, change.previous_actual_at), ("taken", row.planned_at)
        )
        self.assertEqual((change.previous_marked_by, change.previous_marked_at), (self.family, NOW))
        self.assertEqual((change.changed_by, change.changed_at), (self.owner, later))
        self.assertEqual((change.status, change.actual_at), ("planned", None))
        self.assertEqual(change.reason, "Перепутали <приёмы>")
        state = self.client.get(
            reverse("intake_state", args=[row.pk]), headers={"X-Intake-Version": version}
        ).json()
        self.assertTrue(state["can_mark"])
        self.assertFalse(state["can_correct"])
        self.assertIn('name="revision" value="1"', state["html"])
        self.assertNotIn('value="planned"', state["html"])
        self.assertNotIn(undo, state["html"])
        export = self.client.get(reverse("export_report", args=[self.pet.pk, "docx"]))
        with ZipFile(BytesIO(b"".join(export.streaming_content))) as archive:
            document = archive.read("word/document.xml").decode()
            self.assertIn("Без отметки", document)
            self.assertNotIn("Исправлено", document)
            self.assertNotIn("Перепутали", document)
        self.client.force_login(self.family)
        for url in (detail, reverse("correction_log", args=[self.pet.pk])):
            page = self.client.get(url)
            self.assertContains(page, "Перепутали &lt;приёмы&gt;")
            self.assertContains(page, "Без отметки")
            self.assertContains(page, "family")
            self.assertContains(page, "owner")

    def test_undo_skipped_and_remark_reject_stale_forms(self):
        row = self.publish()
        mark = reverse("intake", args=[row.pk])
        undo = reverse("undo_intake", args=[row.pk])
        edit = reverse("correct_intake", args=[row.pk])
        original = {"revision": 0, "status": "skipped"}
        self.client.post(mark, original)
        data = {"revision": 0, "reason": "Не тот приём", "confirm": "on"}
        self.assertEqual(self.client.post(undo, data).status_code, 302)
        self.assertContains(self.client.post(undo, data, follow=True), "уже отменена")
        self.client.post(mark, original)
        self.client.post(mark, {"status": "skipped"})
        row.refresh_from_db()
        self.assertEqual((row.status, row.revision), ("planned", 1))
        self.assertEqual(row.corrections.get().previous_status, "skipped")
        self.assertEqual(
            build_report(self.pet, DAY, DAY)["counts"], {"taken": 0, "skipped": 0, "due": 1}
        )
        new = {"revision": 1, "status": "taken", "actual_at": "2025-01-06T08:03"}
        self.assertEqual(self.client.post(mark, new).status_code, 302)
        self.assertContains(self.client.post(undo, data, follow=True), "уже изменилась")
        self.client.post(edit, {**original, "reason": "Старая форма"})
        row.refresh_from_db()
        self.assertEqual((row.status, row.revision, row.marked_by), ("taken", 1, self.owner))
        self.assertEqual(row.corrections.count(), 1)
        self.assertTrue(schedule.undo_mark(row.pk, self.owner, revision=1, reason="Снова ошибка"))
        self.assertEqual(row.corrections.count(), 2)
        self.assertEqual(row.corrections.first().previous_actual_at, row.actual_at)

    def test_undo_requires_owner_confirmation_version_and_reason(self):
        row = self.publish()
        url = reverse("undo_intake", args=[row.pk])
        data = {"revision": 0, "reason": "Ошибка", "confirm": "on"}
        self.assertEqual(self.client.post(url, data).status_code, 404)
        self.assertFalse(schedule.mark(row.pk, self.family, "skipped", revision=1))
        schedule.mark(row.pk, self.family, "skipped")
        self.client.force_login(self.family)
        self.assertNotContains(self.client.get(reverse("intake", args=[row.pk])), url)
        self.assertEqual(self.client.post(url, data).status_code, 404)
        self.assertFalse(schedule.undo_mark(row.pk, self.family, revision=0, reason="Ошибка"))
        self.client.force_login(self.owner)
        for field, value in (
            ("confirm", ""),
            ("revision", ""),
            ("reason", "  "),
            ("reason", "я" * 501),
        ):
            with self.subTest(field=field):
                page = self.client.post(url, {**data, field: value})
                self.assertIn(field, page.context["undo"].errors)
                self.assertContains(page, "<details open>")
        with self.assertRaises(ValidationError):
            schedule.undo_mark(row.pk, self.owner, revision=0, reason="  ")
        with (
            patch.object(Intake, "save", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            schedule.undo_mark(row.pk, self.owner, revision=0, reason="Ошибка")
        self.assertFalse(row.corrections.exists())
        row.refresh_from_db()
        self.assertEqual((row.status, row.revision), ("skipped", 0))

    def test_undo_preserves_closed_schedule_and_archived_history(self):
        row = self.publish()
        schedule.mark(row.pk, self.family, "skipped")
        schedule.close(self.rx.pk)
        self.assertTrue(schedule.undo_mark(row.pk, self.owner, revision=0, reason="Ошибка"))
        self.assertEqual(self.rx.intakes.filter(status="cancelled").count(), 3)
        row.refresh_from_db()
        self.assertEqual(row.state, "due")
        self.assertEqual(
            self.client.post(
                reverse("delete_course", args=[self.c.pk]), {"confirm": "delete"}
            ).status_code,
            409,
        )
        self.assertFalse(
            schedule.undo_mark(self.rx.intakes.last().pk, self.owner, revision=0, reason="Ошибка")
        )
        other = self.rx.intakes.create(planned_at=NOW)
        schedule.mark(other.pk, self.owner, "skipped")
        self.client.post(
            reverse("delete_course", args=[self.c.pk]),
            {"confirm": "delete", "history": "yes", "version": schedule.deletion_version(self.c)},
        )
        archive = self.client.get(reverse("archived_history", args=[self.pet.pk]))
        for event in (row, other):
            url = reverse("intake", args=[event.pk])
            self.assertContains(archive, url)
            page = self.client.get(url)
            self.assertContains(page, "только для чтения")
            self.assertNotContains(page, "Отменить отметку")
            self.assertNotContains(page, "Сохранить отметку")
            post = {"revision": event.revision, "reason": "Ошибка", "confirm": "on"}
            self.assertEqual(self.client.post(url, {"status": "skipped"}).status_code, 404)
            self.assertEqual(
                self.client.post(reverse("undo_intake", args=[event.pk]), post).status_code, 404
            )
            self.assertFalse(
                schedule.undo_mark(event.pk, self.owner, revision=event.revision, reason="Ошибка")
            )
        self.assertEqual(IntakeCorrection.objects.count(), 1)

    def test_undo_recalculates_demo_report_calendar_and_today(self):
        call_command("seed_demo", stdout=StringIO())
        pet = Pet.objects.get(name="Луна")
        self.client.force_login(pet.owner)
        row = Intake.objects.filter(
            prescription__course__pet=pet, status="taken", planned_at__gte=AT
        ).first()
        before = self.client.get(reverse("today")).context
        report_url = reverse("report", args=[pet.pk])
        counts = self.client.get(report_url).context["counts"]
        self.assertEqual(counts, {"taken": 9, "skipped": 2, "due": 1})
        self.assertTrue(schedule.undo_mark(row.pk, pet.owner, revision=0, reason="Не тот приём"))
        after = self.client.get(reverse("today")).context
        self.assertEqual(after["taken"], before["taken"] - 1)
        self.assertEqual(after["due"], before["due"] + 1)
        self.assertEqual(after["total"], before["total"])
        day = self.client.get(reverse("calendar"), {"mode": "day", "status": "due"})
        self.assertIn(row, day.context["days"][DAY])
        for url in (report_url, reverse("print_report", args=[pet.pk])):
            page = self.client.get(url)
            self.assertNotContains(page, "Не тот приём")
            self.assertEqual(page.context["counts"], {"taken": 8, "skipped": 2, "due": 2})
            self.assertEqual((page.context["total"], page.context["percent"]), (12, 66.7))
            bars = page.context["charts"]["statuses"]
            self.assertEqual([sum(trace["y"]) for trace in bars], [8, 2, 2])

    def test_future_actual_and_early_mark_rejected(self):
        row = self.publish()
        for actual in ("", "2025-01-06T12:01"):
            self.assertContains(
                self.client.post(
                    reverse("intake", args=[row.pk]), {"status": "taken", "actual_at": actual}
                ),
                "фактическое время",
            )
        self.client.post(reverse("intake", args=[self.rx.intakes.last().pk]), {"status": "skipped"})
        self.assertFalse(Intake.objects.exclude(status="planned").exists())

    def test_invalid_actual_time_does_not_save_or_duplicate_errors(self):
        row = self.publish()
        url = reverse("intake", args=[row.pk])
        for value in ("0001-01-01T00:00", "0001-10-10T12:00", "2025-02-29T10:00"):
            with self.subTest(value=value):
                page = self.client.post(url, {"status": "taken", "actual_at": value})
                self.assertEqual(len(page.context["form"].errors["actual_at"]), 1)
        row.refresh_from_db()
        self.assertEqual(row.status, "planned")
        self.assertIsNone(row.actual_at)

    def test_delete_course_requires_owner_confirmation_and_preserves_history(self):
        row = self.publish()
        url = reverse("delete_course", args=[self.c.pk])
        other = Course.objects.create(pet=self.pet, title="Другой", start_date=DAY, end_date=DAY)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url).status_code, 400)
        data = {"confirm": "delete", "version": schedule.deletion_version(self.c)}
        self.client.force_login(self.family)
        self.assertEqual(self.client.post(url, data).status_code, 404)
        schedule.mark(row.pk, self.family, "skipped")
        schedule.correct_mark(
            row.pk, self.owner, revision=0, reason="Поправка", status="taken", actual_at=NOW
        )
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(url, data).status_code, 409)
        conflict = self.client.post(url, {**data, "history": "yes"})
        self.assertEqual(conflict.status_code, 409)
        self.assertIsNone(Course.objects.get(pk=self.c.pk).deleted_at)
        self.assertEqual(
            self.client.post(
                url, {**data, "history": "yes", "version": conflict.json()["version"]}
            ).status_code,
            200,
        )
        row.refresh_from_db()
        self.assertEqual(row.status, "taken")
        self.assertFalse(row.can_correct(self.owner))
        self.assertEqual(row.corrections.count(), 1)
        self.assertFalse(self.rx.intakes.filter(status="planned").exists())
        self.assertEqual(build_report(self.pet, DAY, self.c.end_date)["total"], 0)
        self.assertTrue(self.pet.courses.filter(pk=other.pk, deleted_at=None).exists())
        profile = self.client.get(reverse("pet", args=[self.pet.pk]))
        self.assertNotContains(profile, url)
        self.assertNotContains(profile, self.rx.medicine_name)
        history = self.client.get(reverse("archived_history", args=[self.pet.pk]))
        self.assertContains(history, self.rx.medicine_name)
        self.assertContains(self.client.get(reverse("intake", args=[row.pk])), "Поправка")
        for view, pk in [("edit_course", self.c.pk), ("new_rx", self.c.pk), ("rx", self.rx.pk)]:
            self.assertEqual(self.client.get(reverse(view, args=[pk])).status_code, 404)
        self.assertEqual(self.client.post(url, data).status_code, 404)

    def test_delete_version_changes_with_publication_and_title(self):
        url = reverse("delete_course", args=[self.c.pk])
        page = self.client.get(reverse("pet", args=[self.pet.pk]))
        data = {"confirm": "delete", "version": page.context["courses"][0].deletion_version}
        self.publish()
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 409)
        data["version"] = response.json()["version"]
        Course.objects.filter(pk=self.c.pk).update(title="Другой")
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["title"], "Другой")
        self.assertFalse(self.rx.intakes.filter(status="cancelled").exists())

    def test_delete_completed_course_keeps_catalog_entry(self):
        item = Medication.objects.create(external_uuid=uuid4(), name="Каталог")
        from medications.presentation import snapshot

        self.rx.medication = item
        self.rx.release_snapshot = snapshot(item)
        self.rx.save()
        self.publish()
        schedule.close(self.rx.pk)
        with patch("django.utils.timezone.now", return_value=NOW + timedelta(days=10)):
            url = reverse("delete_course", args=[self.c.pk])
            self.assertEqual(
                self.client.post(
                    url, {"confirm": "delete", "version": schedule.deletion_version(self.c)}
                ).status_code,
                200,
            )
        self.assertTrue(Medication.objects.filter(pk=item.pk).exists())
        self.assertTrue(self.pet.courses.filter(deleted_at__isnull=False).exists())

    def test_close_preserves_past_and_cancels_only_future(self):
        row = self.publish()
        self.client.post(reverse("close", args=[self.rx.pk]))
        self.assertEqual(self.rx.intakes.filter(status="cancelled").count(), 3)
        self.assertEqual(build_report(self.pet, DAY, self.c.end_date)["counts"]["due"], 1)
        self.assertTrue(schedule.mark(row.pk, self.owner, "skipped"))
        self.assertEqual(build_report(self.pet, DAY, self.c.end_date)["total"], 1)

    def test_course_dates_locked_after_publication(self):
        self.publish()
        edit = reverse("edit_course", args=[self.c.pk])
        self.client.post(
            edit,
            {
                "edit_version": self.edit_version(edit),
                "title": "Название",
                "start_date": DAY,
                "end_date": DAY,
            },
        )
        self.c.refresh_from_db()
        self.assertEqual(self.c.title, "Название")
        self.assertEqual(self.c.end_date, DAY + timedelta(days=7))

    def test_progress_per_medicine_and_day_plan(self):
        item = Medication.objects.create(external_uuid=uuid4(), name="Пример")
        from medications.presentation import snapshot

        self.rx.medication = item
        self.rx.release_snapshot = snapshot(item)
        self.rx.save(update_fields=["medication", "release_snapshot"])
        row = self.publish()
        schedule.mark(row.pk, self.owner, "taken", NOW)
        for name, status in [(" пример ", "skipped"), ("Другой", "planned"), ("X", "cancelled")]:
            rx = self.c.prescriptions.create(
                medicine_name=name,
                start_date=DAY,
                end_date=DAY,
                published_at=NOW,
                medication=item if name.strip().casefold() == "пример" else None,
            )
            rx.intakes.create(planned_at=NOW, status=status)
        report = build_report(self.pet, DAY, DAY, self.c)
        self.assertEqual(report["percent"], 33.3)
        first, second = report["by_medicine"]
        self.assertEqual((first["total"], first["percent"], first["skipped"]), (2, 50, 1))
        self.assertEqual((second["percent"], second["due"]), (0, 1))
        day = self.client.get("/")
        self.assertContains(day, "Выполнение по препаратам")
        self.assertEqual(day.context["by_medicine"][0]["upcoming"], 1)
        self.assertContains(self.client.get(reverse("print_report", args=[self.pet.pk])), "50%")

    def test_same_name_manual_and_catalog_ids_across_views_and_exports(self):
        items = [Medication.objects.create(external_uuid=uuid4(), name="Пример") for _ in range(2)]
        rows = []
        for i, item in enumerate([None, None, items[0], items[1], items[0]]):
            rx = self.c.prescriptions.create(
                medicine_name="Пример",
                dose_text=f"Доза {i}",
                medication=item,
                start_date=DAY,
                end_date=DAY,
                published_at=AT,
            )
            rows.append(rx.intakes.create(planned_at=AT + timedelta(hours=i)))
        rows[0].prescription.intakes.create(planned_at=NOW + timedelta(seconds=1))
        for row in rows[:4]:
            schedule.mark(row.pk, self.family, "skipped")
        for row in (rows[0], rows[2]):
            schedule.correct_mark(
                row.pk, self.owner, revision=0, reason="Поправка", status="taken", actual_at=NOW
            )
        schedule.close(rows[1].prescription_id)
        deleted = self.pet.courses.create(title="Удалённый", start_date=DAY, end_date=DAY)
        extra = deleted.prescriptions.create(
            medicine_name="Пример",
            medication=items[0],
            start_date=DAY,
            end_date=DAY,
            published_at=AT,
        )
        schedule.mark(extra.intakes.create(planned_at=NOW).pk, self.owner, "taken", NOW)
        self.client.post(
            reverse("delete_course", args=[deleted.pk]),
            {
                "confirm": "delete",
                "version": schedule.deletion_version(deleted),
                "history": "yes",
            },
        )

        today = self.client.get("/").context
        self.assertEqual((today["taken"], today["total"]), (2, 6))
        self.assertEqual([m["percent"] for m in today["by_medicine"]], [50, 0, 50, 0])
        card = self.client.get(reverse("pet", args=[self.pet.pk])).context["medication_groups"]
        by_id = {rx.pk: rx.percent for group in card.values() for rx in group}
        self.assertEqual([by_id[r.prescription_id] for r in rows], [50, 0, 100, 0, 0])
        self.assertNotIn(extra.pk, by_id)

        params = {"start_date": DAY, "end_date": DAY}
        page = self.client.get(reverse("report", args=[self.pet.pk]), params)
        groups = page.context["by_medicine"]
        self.assertEqual(page.context["percent"], 40)
        self.assertEqual([m["percent"] for m in groups], [100, 0, 50, 0])
        self.assertEqual([m["total"] for m in groups], [1, 1, 2, 1])
        self.assertEqual(len({m["name"] for m in groups}), 4)
        self.assertEqual(groups[2]["prescription_ids"], {rows[i].prescription_id for i in (2, 4)})
        for ext in ("csv", "docx", "xlsx"):
            url = reverse("export_report", args=[self.pet.pk, ext])
            body = b"".join(self.client.get(url, params).streaming_content)
            if ext == "csv":
                text = body.decode("utf-8-sig")
                records = list(csv.DictReader(StringIO(text), delimiter=";"))
                self.assertEqual(
                    [float(r["Выполнение по препарату, %"]) for r in records],
                    [100, 0, 50, 0, 50, 100],
                )
            else:
                with ZipFile(BytesIO(body)) as archive:
                    xml = "word/document.xml" if ext == "docx" else "xl/sharedStrings.xml"
                    text = archive.read(xml).decode()
            for group in groups:
                self.assertIn(group["name"], text)

    def test_local_midnight_exclusive_stop_and_course_filter(self):
        other = Course.objects.create(
            pet=self.pet, title="Другой курс", start_date=DAY, end_date=DAY
        )
        self.publish()
        for delta in (0, 86399, 86400):
            Intake.objects.create(prescription=self.rx, planned_at=AT + timedelta(seconds=delta))
            Observation.objects.create(
                pet=self.pet,
                author=self.owner,
                observed_at=AT + timedelta(seconds=delta),
                weight_kg=4 + delta / 86400,
            )
        data = build_report(self.pet, DAY, DAY)
        self.assertEqual(len(data["timeline"][0][1]), 6)
        self.assertEqual(data["delta"], Decimal("1.000"))
        selected = build_report(self.pet, DAY, DAY, other)
        self.assertEqual(selected["total"], 0)
        self.assertEqual(len(selected["charts"]["weight"][0]["x"]), 2)
        self.assertIsNone(selected["percent"])

    def test_report_downloads_use_corrected_marks_charts_and_course_filter(self):
        row = self.publish()
        schedule.mark(row.pk, self.family, "skipped")
        schedule.correct_mark(
            row.pk, self.owner, revision=0, reason="Поправка", status="taken", actual_at=NOW
        )
        self.pet.observations.create(
            author=self.owner, observed_at=NOW, weight_kg="4.25", note="=1+1"
        )
        self.client.force_login(self.family)
        params = {"course": self.c.pk, "start_date": DAY, "end_date": DAY}
        for ext in ("pdf", "docx", "xlsx", "csv"):
            url = reverse("export_report", args=[self.pet.pk, ext])
            response = self.client.get(url, params)
            self.assertEqual(response.status_code, 200)
            self.assertIn(f".{ext}", response["Content-Disposition"])
            self.assertIn("no-store", response["Cache-Control"])
            body = b"".join(response.streaming_content)
            if ext == "pdf":
                self.assertTrue(body.startswith(b"%PDF-"))
                self.assertIn(b"/Image", body)
            elif ext == "csv":
                text = body.decode("utf-8-sig")
                self.assertIn("Выполнен", text)
                self.assertNotIn("Пропущен", text)
                self.assertIn("'=1+1", text)
                self.assertNotIn("2025-01-13", text)
            else:
                with ZipFile(BytesIO(body)) as archive:
                    self.assertIsNone(archive.testzip())
                    if ext == "docx":
                        self.assertIn("Исправлено", archive.read("word/document.xml").decode())
                        self.assertIn("word/media/image2.png", archive.namelist())
                    else:
                        self.assertIn("xl/charts/chart2.xml", archive.namelist())
                        self.assertNotIn(b"<f>", archive.read("xl/worksheets/sheet5.xml"))

    def test_report_export_validates_access_dates_and_empty_period(self):
        url = reverse("export_report", args=[self.pet.pk, "pdf"])
        self.assertEqual(self.client.get(url, {"course": 999}).status_code, 400)
        self.assertEqual(self.client.get(url, {"end_date": "bad"}).status_code, 400)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_empty_period_and_single_weight(self):
        self.assertContains(
            self.client.get(reverse("report", args=[self.pet.pk])), "Нет данных для расчёта"
        )
        self.pet.observations.create(author=self.family, observed_at=NOW, weight_kg="3.125")
        data = build_report(self.pet, DAY, DAY)
        self.assertIsNone(data["delta"])
        self.assertIsNone(data["delay"])

    def test_current_month_week_switch_preserves_selected_date_and_filter(self):
        url = reverse("calendar")
        selected = DAY + timedelta(days=10)
        month = self.client.get(url, {"mode": "month", "date": selected, "pet": self.pet.pk})
        week = self.client.get(url + month.context["week_url"])
        current = self.client.get(url + month.context["this_week"])
        self.assertEqual(week.context["start"], DAY + timedelta(days=7))
        self.assertEqual(week.context["form"].cleaned_data["date"], selected)
        self.assertEqual(week.context["form"].cleaned_data["pet"], self.pet)
        self.assertEqual(current.context["start"], DAY)

    def test_report_pet_switch_preserves_period_without_old_course(self):
        other = self.owner.pets.create(name="Туча", species="dog")
        start, end = DAY - timedelta(days=5), DAY - timedelta(days=2)
        params = {"start_date": start.isoformat(), "end_date": end.isoformat()}
        response = self.client.get(
            reverse("report", args=[self.pet.pk]), {**params, "course": self.c.pk}
        )
        self.assertEqual(response.context["course"], self.c)
        params["report_zone"] = "Asia/Yekaterinburg"
        switch = reverse("report", args=[other.pk]) + "?" + urlencode(params)
        self.assertContains(response, f'href="{escape(switch)}"')
        switched = self.client.get(switch)
        document = html.fromstring(switched.content.decode())
        button = document.get_element_by_id("report-print")
        form = document.get_element_by_id(button.get("form"))
        fields = dict(form.form_values())
        self.assertEqual(fields, {**params, "course": ""})
        printed = self.client.get(button.get("formaction"), fields)
        for page in (switched, printed):
            self.assertEqual(page.context["pet"], other)
            self.assertEqual((page.context["start"], page.context["end"]), (start, end))
            self.assertIsNone(page.context["course"])
        self.assertTrue(printed.context["printing"])

    def test_day_calendar_status_and_order(self):
        self.publish()
        for status, hour in (("due", "08:00"), ("upcoming", "20:00")):
            r = self.client.get(
                reverse("calendar"),
                {
                    "date": DAY,
                    "mode": "day",
                    "status": status,
                    "pet": self.pet.pk,
                    "course": self.c.pk,
                },
            )
            self.assertContains(r, hour)
            self.assertEqual(len(r.context["days"][DAY]), 1)

    def test_calendar_rejects_another_pets_course_and_limits_choices(self):
        pet = self.owner.pets.create(name="Туча", species="dog")
        course = pet.courses.create(title="Прогулки", start_date=DAY, end_date=DAY)
        url = reverse("calendar")
        for mode in ("month", "week", "day"):
            with self.subTest(mode=mode):
                params = {"pet": self.pet.pk, "mode": mode}
                page = self.client.get(url, params)
                self.assertQuerySetEqual(page.context["form"].fields["course"].queryset, [self.c])
                self.assertContains(page, 'id="calendar-courses"')
                invalid = self.client.get(url, {**params, "course": course.pk})
                self.assertContains(invalid, "Выбранный курс относится к другому питомцу.")
                self.assertNotIn("days", invalid.context)
        only_course = self.client.get(url, {"course": course.pk})
        self.assertEqual(only_course.context["form"].cleaned_data["course"], course)

    def test_calendar_options_exclude_inaccessible_courses(self):
        pet = self.other.pets.create(name="Туча", species="dog")
        course = pet.courses.create(title="Чужой курс", start_date=DAY, end_date=DAY)
        self.client.force_login(self.family)
        page = self.client.get(reverse("calendar"), {"course": course.pk})
        self.assertIn("course", page.context["form"].errors)
        self.assertNotContains(page, course.title)
        self.assertContains(page, self.c.title)

    def test_family_observation_in_report_print_and_chart(self):
        self.client.force_login(self.family)
        url = reverse("observe", args=[self.pet.pk])
        for fields in (
            {},
            {"weight_kg": -1},
            {"observed_at": "2025-01-07T11:00", "note": "Будущее"},
        ):
            r = self.client.post(
                url, {"submission_id": uuid4(), "observed_at": "2025-01-06T11:00", **fields}
            )
            self.assertTrue(r.context["form"].errors)
        self.client.post(
            url,
            {
                "submission_id": uuid4(),
                "observed_at": "2025-01-06T11:00",
                "weight_kg": "4.25",
                "note": "Хорошо ест",
            },
        )
        self.client.post(
            url, {"submission_id": uuid4(), "observed_at": "2025-01-06T11:30", "note": "Спит"}
        )
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse("pet", args=[self.pet.pk])), "4,25 кг")
        for name in ("report", "print_report"):
            r = self.client.get(reverse(name, args=[self.pet.pk]))
            self.assertContains(r, "Хорошо ест")
            self.assertEqual(r.context["charts"]["weight"][0]["y"], [4.25])
            self.assertContains(r, "4,25 кг")
        self.assertEqual(
            self.client.post(
                reverse("edit_observation", args=[self.pet.pk, Observation.objects.first().pk])
            ).status_code,
            404,
        )

    def test_outsider_cannot_read_or_post(self):
        row = self.publish()
        self.client.force_login(self.other)
        for name, pk in [
            ("pet", self.pet.pk),
            ("diary", self.pet.pk),
            ("report", self.pet.pk),
            ("print_report", self.pet.pk),
            ("rx", self.rx.pk),
            ("intake", row.pk),
            ("observe", self.pet.pk),
            ("close", self.rx.pk),
        ]:
            url = reverse(name, args=[pk])
            self.assertIn(self.client.get(url).status_code, [404, 405])
            self.assertEqual(
                self.client.post(url, {"status": "skipped", "note": "чужая запись"}).status_code,
                404,
            )
        self.assertNotContains(self.client.get("/"), "Ириска")
        row.refresh_from_db()
        self.assertEqual(row.status, "planned")
        self.assertFalse(Observation.objects.exists())

    def test_family_read_and_owner_only_actions(self):
        self.client.force_login(self.family)
        self.assertEqual(self.client.get(reverse("rx", args=[self.rx.pk])).status_code, 404)
        self.publish()
        self.assertEqual(
            self.client.get(reverse("print_report", args=[self.pet.pk])).status_code, 200
        )
        for name, pk in [
            ("edit_pet", self.pet.pk),
            ("new_course", self.pet.pk),
            ("edit_course", self.c.pk),
            ("new_rx", self.c.pk),
            ("close", self.rx.pk),
            ("publish", self.rx.pk),
            ("pet", self.pet.pk),
        ]:
            self.assertEqual(
                self.client.post(reverse(name, args=[pk]), {"username": "outsider"}).status_code,
                404,
            )

    def test_grant_and_revoke(self):
        url = reverse("pet", args=[self.pet.pk])
        self.client.post(url, {"username": "outsider"})
        member = self.pet.access.get(user=self.other)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.force_login(self.owner)
        self.client.post(reverse("revoke", args=[self.pet.pk, member.pk]))
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_theme_picker_on_guest_and_account_pages_but_not_in_print(self):
        printing = self.client.get(reverse("print_report", args=[self.pet.pk]))
        self.assertTemplateNotUsed(printing, "theme.html")
        self.assertNotContains(printing, "theme.js")
        guest = Client()
        for name, client in (("today", self.client), ("login", guest), ("register", guest)):
            with self.subTest(page=name):
                page = client.get(reverse(name))
                self.assertTemplateUsed(page, "theme.html", count=1)
                self.assertContains(page, "theme.js", count=1)
                for mode in ("light", "dark", "system"):
                    self.assertContains(page, f'name="theme" value="{mode}"', count=1)

    def test_authentication_registration_and_post_logout(self):
        self.client.logout()
        self.assertRedirects(self.client.get("/"), "/login/?next=/")
        pw = "A-test-only-password-932"
        self.assertRedirects(
            self.client.post(
                "/register/", {"username": "newowner", "password1": pw, "password2": pw}
            ),
            "/",
        )
        self.assertEqual(self.client.get("/logout/").status_code, 405)
        self.assertRedirects(self.client.post("/logout/"), "/login/")

    def test_repeatable_demo_and_reference_report(self):
        for _ in range(2):
            call_command("seed_demo", stdout=StringIO())
        pet = Pet.objects.get(name="Луна")
        self.assertEqual(Intake.objects.count(), 15)
        data = build_report(pet, DAY - timedelta(days=5), DAY + timedelta(days=2))
        self.assertEqual(data["counts"], {"taken": 9, "skipped": 2, "due": 1})
        self.assertEqual(data["percent"], 75)
        self.assertEqual(data["delay"], 10)
        self.assertEqual(data["delta"], Decimal("0.100"))
        self.assertEqual(len(data["missed_courses"]), 1)
        bars = data["charts"]["statuses"]
        self.assertEqual([trace["uid"] for trace in bars], ["taken", "skipped", "due"])
        self.assertEqual([sum(trace["y"]) for trace in bars], [9, 2, 1])
        self.assertEqual(
            bars[0]["x"], [(DAY - timedelta(days=i)).isoformat() for i in (3, 2, 1, 0)]
        )

    def test_seed_does_not_replace_existing_user(self):
        User.objects.create_user("demo_owner")
        with self.assertRaises(CommandError):
            call_command("seed_demo", stdout=StringIO())
        self.assertFalse(User.objects.filter(username="demo_family").exists())

    def test_month_default_and_event_links(self):
        row = self.publish()
        page = self.client.get(reverse("calendar"))
        self.assertTrue(page.context["month"])
        self.assertEqual(len(page.context["days"]), 31)
        self.assertContains(page, reverse("intake", args=[row.pk]))
        self.assertIn("2024-12-01", page.context["prev"])
        self.assertIn("2025-02-01", page.context["following"])

    def test_leap_month_and_week_navigation_keep_filters(self):
        url = reverse("calendar")
        page = self.client.get(url, {"date": "2024-02-12", "pet": self.pet.pk})
        self.assertEqual(len(page.context["days"]), 29)
        self.assertEqual(len(page.context["cells"]) % 7, 0)
        week = self.client.get(url + page.context["this_week"])
        self.assertEqual(week.context["start"], DAY)
        following = self.client.get(url + week.context["following"])
        self.assertEqual(following.context["start"], DAY + timedelta(days=7))
        self.assertEqual(following.context["form"].cleaned_data["pet"], self.pet)
        previous = self.client.get(url + following.context["prev"])
        self.assertEqual(previous.context["start"], DAY)

    def test_calendar_navigation_stops_at_supported_dates(self):
        url = reverse("calendar")
        for mode in ("day", "week", "month"):
            for day, blocked, allowed in (
                ("0002-01-01", "prev", "following"),
                ("9998-12-31", "following", "prev"),
            ):
                with self.subTest(mode=mode, day=day):
                    page = self.client.get(url, {"mode": mode, "date": day, "pet": self.pet.pk})
                    self.assertIsNone(page.context[blocked])
                    self.assertNotContains(page, "date=0001-")
                    self.assertNotContains(page, "date=9999-")
                    adjacent = self.client.get(url + page.context[allowed])
                    self.assertFalse(adjacent.context["form"].errors)
                    back = self.client.get(url + adjacent.context[blocked])
                    self.assertFalse(back.context["form"].errors)
                    self.assertIn(date.fromisoformat(day), back.context["days"])
                    self.assertEqual(back.context["form"].cleaned_data["pet"], self.pet)
