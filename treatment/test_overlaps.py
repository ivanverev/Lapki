from concurrent.futures import ThreadPoolExecutor
from datetime import date, time, timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from medications.models import Medication
from pets.models import Pet, PetAccess

from .models import Course, Intake, Prescription
from .services import schedule

START = date(2027, 1, 18)
END = START + timedelta(days=3)


def course(pet, title="Первый курс"):
    return Course.objects.create(pet=pet, title=title, start_date=START, end_date=END)


def draft(parent, medication=None, hour=8, **changes):
    fields = {
        "medication": medication,
        "medicine_name": "Тест Ёж",
        "dose_text": "1 порция",
        "start_date": START,
        "end_date": END,
        "schedule": "daily",
    }
    rx = parent.prescriptions.create(**(fields | changes))
    rx.slots.create(weekday=0, local_time=time(hour))
    return rx


class OverlapTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user("owner")
        cls.pet = Pet.objects.create(owner=cls.owner, name="Луна", species="cat")
        cls.course = course(cls.pet)
        cls.med = Medication.objects.create(external_uuid=uuid4(), name="Тест Ёж")
        cls.old = draft(cls.course, cls.med)
        schedule.publish(
            cls.old.pk, user=cls.owner, expected_version=schedule.preview_version(cls.old)
        )

    def setUp(self):
        self.client.force_login(self.owner)

    def preview(self, rx):
        return self.client.get(reverse("rx", args=[rx.pk]))

    def consent(self, rx):
        page = self.preview(rx)
        tokens = [match.token for match in page.context["overlaps"]]
        for token in tokens:
            self.assertContains(page, f'name="confirm_overlap" value="{token}" required')
        return {"preview_version": page.context["preview_version"], "confirm_overlap": tokens}

    def post(self, rx, data):
        return self.client.post(reverse("publish", args=[rx.pk]), data, follow=True)

    def test_same_course_requires_specific_consent_and_post_is_idempotent(self):
        rx = draft(self.course, self.med)
        page = self.preview(rx)
        self.assertContains(page, "Одна карточка препарата")
        self.assertContains(page, "Совпадений — 4")
        self.assertContains(page, reverse("edit_rx", args=[rx.pk]))
        self.assertNotContains(page, "Дозы записаны по-разному")
        data = self.consent(rx)
        for invalid in ([], ["yes"], data["confirm_overlap"] * 2):
            page = self.post(rx, {**data, "confirm_overlap": invalid})
            self.assertContains(page, "Подтвердите каждое пересечение")
            self.assertEqual(Intake.objects.count(), 4)
            self.assertFalse(rx.intakes.exists())
        self.assertContains(self.post(rx, data), "График опубликован")
        self.assertContains(self.post(rx, data), "График уже опубликован")
        self.assertEqual(Intake.objects.count(), 8)
        self.assertEqual(
            list(rx.intakes.values_list("planned_at", flat=True)),
            list(self.old.intakes.values_list("planned_at", flat=True)),
        )

    def test_previous_day_repeats_after_midnight(self):
        from pets.civil import civil_dates

        from .services.reporting import build_report

        day = date(2009, 10, 31)
        tomorrow = day + timedelta(days=1)
        parent = self.pet.courses.create(
            title="Осень", start_date=day, end_date=tomorrow, schedule_zone="America/St_Johns"
        )
        rx = draft(parent, start_date=day, end_date=day, schedule="hours", interval=1)
        rx.slots.update(local_time=time(22, 30))
        self.assertEqual(schedule.summary(rx)["count"], 3)
        rx.end_date = tomorrow
        rx.save()
        schedule.publish(rx.pk, user=self.pet.owner, expected_version=schedule.preview_version(rx))
        with timezone.override(parent.zone):
            for start, end, count in [(day, day, 3), (tomorrow, tomorrow, 24), (day, tomorrow, 27)]:
                self.assertEqual(
                    rx.intakes.filter(civil_dates(start, end + timedelta(days=1))).count(), count
                )
                report = build_report(self.pet, start, end, report_zone=parent.schedule_zone)
                self.assertEqual(report["total"], count)

    def test_partial_hourly_overlap_across_courses_matches_actual_instants_and_id(self):
        rx = draft(
            course(self.pet, "Второй курс"),
            self.med,
            hour=20,
            schedule="hours",
            interval=36,
            medicine_name="Обновлённое название",
            dose_text="2 порции",
        )
        page = self.preview(rx)
        for text in (
            "Первый курс",
            "Второй курс",
            "Тест Ёж",
            "Обновлённое название",
            "1 порция",
            "2 порции",
            "Дозы записаны по-разному",
            "Совпадений — 1",
            "Первое совпадение · 20.01.2027 08:00",
            "18.01.2027 – 21.01.2027",
        ):
            self.assertContains(page, text)
        self.assertFalse(page.context["overlaps"][0].possible)
        self.post(rx, self.consent(rx))
        self.assertEqual(rx.intakes.count(), 3)

    def test_hourly_overlap_counts_both_instants_of_a_repeated_local_hour(self):
        day = date(2014, 10, 26)
        parent = self.pet.courses.create(title="Архив", start_date=day, end_date=day)
        old, rx = [
            draft(
                parent, self.med, hour=0, schedule="hours", interval=1, start_date=day, end_date=day
            )
            for _ in range(2)
        ]
        schedule.publish(old.pk, user=self.owner, expected_version=schedule.preview_version(old))
        self.assertEqual(old.intakes.count(), 25)
        self.assertContains(self.preview(rx), "Совпадений — 25")

    def test_other_time_pet_card_and_manual_name_are_independent(self):
        pet = Pet.objects.create(owner=self.owner, name="Марс", species="dog")
        other = Medication.objects.create(external_uuid=uuid4(), name=self.med.name)
        for rx in (
            draft(self.course, self.med, hour=9),
            draft(course(pet), self.med),
            draft(self.course, other),
            draft(self.course, medicine_name="Тест Ёж плюс"),
        ):
            with self.subTest(rx=rx.pk):
                data = self.consent(rx)
                self.assertEqual(data["confirm_overlap"], [])
                self.post(rx, data)
                self.assertEqual(rx.intakes.count(), 4)

    def test_manual_name_in_either_schedule_is_only_a_possible_match(self):
        for existing, new in ((self.med, None), (None, self.med), (None, None)):
            with self.subTest(existing=existing, new=new):
                Prescription.objects.filter(pk=self.old.pk).update(medication=existing)
                rx = draft(self.course, new, medicine_name="  тЕст\u00a0  ЕЖ  ")
                page = self.preview(rx)
                self.assertContains(page, "Возможное совпадение по названию")
                self.assertNotContains(page, "Одна карточка препарата")
                self.post(rx, {"preview_version": page.context["preview_version"]})
                self.assertFalse(rx.intakes.exists())

    def test_only_planned_events_in_open_published_schedules_count(self):
        rx = draft(course(self.pet), self.med)
        rows = list(self.old.intakes.all())
        for row, status in zip(rows, ["cancelled", "skipped", "taken"]):
            row.status = status
            row.actual_at = row.planned_at if status == "taken" else None
            row.save()
        (match,) = self.preview(rx).context["overlaps"]
        self.assertEqual((match.count, match.first), (1, rows[-1].planned_at))
        self.course.deleted_at = timezone.now()
        self.course.save()
        self.assertEqual(self.preview(rx).context["overlaps"], [])
        self.course.deleted_at = None
        self.course.save()
        Prescription.objects.filter(pk=self.old.pk).update(closed_at=timezone.now())
        self.assertEqual(self.preview(rx).context["overlaps"], [])

    def test_stale_or_reused_confirmation_cannot_publish(self):
        rx = draft(self.course, self.med)
        other = draft(self.course, self.med)
        data = self.consent(rx)
        self.post(other, data)
        self.assertFalse(other.intakes.exists())
        for change in (
            lambda: Prescription.objects.filter(pk=rx.pk).update(dose_text="3 порции"),
            lambda: Prescription.objects.filter(pk=self.old.pk).update(dose_text="4 порции"),
            lambda: self.old.slots.update(local_time=time(10)),
            lambda: self.old.intakes.filter(pk=self.old.intakes.last().pk).update(
                status="cancelled"
            ),
            lambda: self.old.intakes.update(status="cancelled"),
        ):
            change()
            page = self.post(rx, data)
            self.assertContains(page, "Проверьте назначение ещё раз")
            current = self.consent(rx)
            self.assertNotEqual(data, current)
            self.post(rx, {**data, "preview_version": current["preview_version"]})
            self.assertFalse(rx.intakes.exists())
            data = current

    def test_changed_middle_event_invalidates_same_count_first_and_last(self):
        rx = draft(self.course, self.med)
        data = self.consent(rx)
        middle = self.old.intakes.all()[1]
        middle.delete()
        self.old.intakes.create(planned_at=middle.planned_at)
        self.post(rx, data)
        self.assertFalse(rx.intakes.exists())

    @override_settings(MAX_INTAKES_PER_PRESCRIPTION=1000)
    def test_limit_sized_overlap_across_batches_and_atomic_rollback(self):
        start = END + timedelta(days=1)
        end = start + timedelta(days=999)
        parent = self.pet.courses.create(title="Длинный курс", start_date=start, end_date=end)
        old = draft(parent, self.med, start_date=start, end_date=end)
        rx = draft(parent, self.med, start_date=start, end_date=end)
        schedule.publish(old.pk, user=self.owner, expected_version=schedule.preview_version(old))
        page = self.preview(rx)
        (match,) = page.context["overlaps"]
        self.assertEqual(match.count, 1000)
        self.assertEqual(match.first, old.intakes.first().planned_at)
        self.assertEqual(match.last, old.intakes.last().planned_at)
        insert = Intake.objects.bulk_create

        def fail_second_batch(rows):
            if rx.intakes.exists():
                raise RuntimeError("second batch")
            return insert(rows)

        with (
            patch.object(Intake.objects, "bulk_create", side_effect=fail_second_batch),
            self.assertRaisesMessage(RuntimeError, "second batch"),
        ):
            schedule.publish(
                rx.pk,
                user=self.owner,
                expected_version=page.context["preview_version"],
                confirmations=[match.token],
            )
        rx.refresh_from_db()
        self.assertIsNone(rx.published_at)
        self.assertFalse(rx.intakes.exists())
        self.assertEqual(old.intakes.count(), 1000)

    def test_new_overlap_requires_a_fresh_preview_and_all_confirmations(self):
        rx = draft(self.course, self.med)
        data = self.consent(rx)
        second = draft(course(self.pet), self.med)
        self.post(second, self.consent(second))
        self.post(rx, data)
        self.assertFalse(rx.intakes.exists())
        self.assertContains(self.preview(rx), "Всего совпадающих приёмов в календаре — 8")
        data = self.consent(rx)
        self.assertEqual(len(data["confirm_overlap"]), 2)
        self.post(rx, {**data, "confirm_overlap": data["confirm_overlap"][:1]})
        self.assertFalse(rx.intakes.exists())
        self.post(rx, data)
        self.assertEqual(Intake.objects.count(), 12)

    def test_owner_rechecked_inside_publish_and_deleted_course_rejected(self):
        rx = draft(self.course, self.med)
        data = self.consent(rx)
        member = get_user_model().objects.create_user("member")
        PetAccess.objects.create(user=member, pet=self.pet)
        self.client.force_login(member)
        self.assertEqual(self.preview(rx).status_code, 404)
        self.assertEqual(self.post(rx, data).status_code, 404)
        with self.assertRaises(Prescription.DoesNotExist):
            schedule.publish(
                rx.pk,
                user=member,
                expected_version=data["preview_version"],
                confirmations=data["confirm_overlap"],
            )
        self.client.force_login(self.owner)
        self.course.deleted_at = timezone.now()
        self.course.save()
        self.assertEqual(self.post(rx, data).status_code, 404)
        self.assertFalse(rx.intakes.exists())

    @override_settings(MAX_INTAKES_PER_PRESCRIPTION=3)
    def test_size_checked_before_matching_on_get_and_post(self):
        rx = draft(self.course, self.med)
        with patch.object(schedule, "find_overlaps") as find:
            self.assertNotContains(self.preview(rx), "confirm_overlap")
            self.post(rx, {"preview_version": schedule.preview_version(rx)})
            find.assert_not_called()
        self.assertFalse(rx.intakes.exists())


class ConcurrentPublicationTests(TransactionTestCase):
    def test_two_connections_cannot_silently_publish_different_drafts(self):
        owner = get_user_model().objects.create_user("owner")
        pet = Pet.objects.create(owner=owner, name="Луна", species="cat")
        med = Medication.objects.create(external_uuid=uuid4(), name="Тест Ёж")
        drafts = [draft(course(pet, title), med) for title in ("А", "Б")]
        barrier = Barrier(2, timeout=10)

        def publish(rx):
            try:
                # Both connections have seen an empty calendar before either POST.
                plan = schedule.publication_plan(rx, 4)
                self.assertFalse(plan.overlaps)
                identity = id(connection.connection)
                barrier.wait()
                try:
                    result = schedule.publish(rx.pk, user=owner, expected_version=plan.version)
                except ValidationError as exc:
                    self.assertIn("Проверьте", exc.messages[0])
                    result = False
                return identity, result
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(publish, drafts))
        self.assertNotEqual(results[0][0], results[1][0])
        self.assertCountEqual([result for _, result in results], [True, False])
        self.assertEqual(Intake.objects.count(), 4)
        remaining = Prescription.objects.get(published_at=None)
        plan = schedule.publication_plan(remaining, 4)
        self.assertEqual(len(plan.overlaps), 1)
        schedule.publish(
            remaining.pk,
            user=owner,
            expected_version=plan.version,
            confirmations=[plan.overlaps[0].token],
        )
        self.assertEqual(Intake.objects.count(), 8)
