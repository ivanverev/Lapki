import csv
from datetime import UTC, date, datetime, time, timedelta
from io import BytesIO, StringIO
from itertools import pairwise
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from PIL import ImageDraw

from pets.charts import weight_chart
from pets.forms import ObservationForm
from pets.models import Pet, PetAccess, TimePreference
from pets.zones import LEGACY_ZONE, ZONE_CHOICES, ZoneForm, zone_name

from .forms import MarkForm
from .models import Course, Intake
from .services import schedule
from .test_report_snapshot import document_text, read_sheet

MOSCOW = "Europe/Moscow"
BERLIN = "Europe/Berlin"
DAY = date(2026, 12, 21)
PREVIOUS = DAY - timedelta(days=1)
PLAN = datetime(2026, 12, 20, 19, 5, tzinfo=UTC)
ACTUAL = PLAN + timedelta(minutes=3)


class TimeMigrationTests(TransactionTestCase):
    def test_existing_instants_survive_both_migrations(self):
        before = [
            ("pets", "0007_pet_custom_species"),
            ("treatment", "0007_allow_unmarked_correction"),
        ]
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate(before)
        old = executor.loader.project_state(before).apps
        user = old.get_model("auth", "User").objects.create(username="before")
        pet = old.get_model("pets", "Pet").objects.create(owner=user, name="Луна", species="cat")
        course = old.get_model("treatment", "Course").objects.create(
            pet=pet, title="Курс", start_date=DAY, end_date=DAY
        )
        rx = old.get_model("treatment", "Prescription").objects.create(
            course=course, start_date=DAY, end_date=DAY, published_at=PLAN
        )
        values = (PLAN.replace(microsecond=123456), ACTUAL.replace(microsecond=654321))
        event = old.get_model("treatment", "Intake").objects.create(
            prescription=rx,
            status="taken",
            planned_at=values[0],
            actual_at=values[1],
            marked_by=user,
            marked_at=ACTUAL + timedelta(seconds=1),
        )
        with timezone.override(MOSCOW):
            MigrationExecutor(connection).migrate(latest)
        self.assertEqual(Course.objects.get(pk=course.pk).schedule_zone, LEGACY_ZONE)
        self.assertEqual(
            list(Intake.objects.values_list("pk", "planned_at", "actual_at")), [(event.pk, *values)]
        )


class PersonalTimeTests(TestCase):
    def setUp(self):
        self.enterContext(patch("django.utils.timezone.now", return_value=ACTUAL))
        self.owner = get_user_model().objects.create_user("owner")
        self.member = get_user_model().objects.create_user("member")
        self.pet = Pet.objects.create(owner=self.owner, name="Луна", species="cat", birth_date=DAY)
        PetAccess.objects.create(user=self.member, pet=self.pet)
        self.course = self.pet.courses.create(title="Курс", start_date=DAY, end_date=DAY)
        self.rx = self.course.prescriptions.create(
            medicine_name="Таблетка", dose_text="1", start_date=DAY, end_date=DAY, schedule="daily"
        )
        self.rx.slots.create(weekday=0, local_time=time(0, 5))
        self.version = schedule.preview_version(self.rx)
        schedule.publish(self.rx.pk, user=self.owner, expected_version=self.version)
        self.row = self.rx.intakes.get()
        self.client.force_login(self.member)
        self.change_zone(MOSCOW)

    def change_zone(self, zone):
        response = self.client.post(reverse("time_settings"), {"zone": zone})
        self.assertRedirects(response, reverse("today"), fetch_redirect_response=False)

    def test_one_instant_calendar_today_and_journal(self):
        self.assertEqual(self.row.planned_at, PLAN)
        page = self.client.get(reverse("today"))
        self.assertEqual(page.context["due_count"], 1)
        self.assertEqual(page.context["day"], PREVIOUS)
        self.assertContains(page, "22:05")
        self.assertEqual(
            self.client.post(
                reverse("intake", args=[self.row.pk]),
                {"status": "taken", "actual_at": "2026-12-20T22:08", "view_zone": MOSCOW},
            ).status_code,
            302,
        )
        self.row.refresh_from_db()
        self.assertEqual(self.row.actual_at, ACTUAL)
        self.assertEqual(self.row.marked_by, self.member)
        self.assertFalse(schedule.recorded_time_error(self.row, ACTUAL))
        self.assertContains(self.client.get(reverse("pet", args=[self.pet.pk])), "Выполнено 1 из 1")
        self.pet.observations.create(author=self.member, observed_at=ACTUAL, note="Всё хорошо")
        schedule.correct_mark(
            self.row.pk, self.owner, revision=0, status="taken", actual_at=PLAN, reason="Уточнение"
        )
        for user, day, zone, at, actual in (
            (self.member, PREVIOUS, MOSCOW, "22:05", "22:08"),
            (self.owner, DAY, LEGACY_ZONE, "00:05", "00:08"),
        ):
            self.client.force_login(user)
            self.assertEqual(self.client.get("/").context["day"], day)
            page = self.client.get(reverse("calendar"), {"date": day, "mode": "day"})
            self.assertEqual(page.context["days"][day], [self.row])
            self.assertContains(page, at)
            self.assertContains(page, "Москва" if zone == MOSCOW else "Екатеринбург")
            history = self.client.get(reverse("correction_log", args=[self.pet.pk]))
            self.assertContains(history, actual)
            self.assertContains(history, at)
            self.assertContains(self.client.get(reverse("diary", args=[self.pet.pk])), actual)
            snapshot = self.client.get(reverse("intake_state", args=[self.row.pk])).json()
            self.assertEqual(datetime.fromisoformat(snapshot["actual_at"]), PLAN)
            self.assertEqual(snapshot["zone"], zone)
            page = self.client.get(
                reverse("report", args=[self.pet.pk]), {"start_date": day, "end_date": day}
            )
            self.assertEqual(page.context["daily"][0]["taken"], 1)
            self.assertEqual(page.context["timeline"][0][0], day)
            self.assertContains(page, at)
        self.change_zone(MOSCOW)
        self.assertFalse(
            schedule.publish(self.rx.pk, user=self.owner, expected_version=self.version)
        )
        self.assertEqual(
            list(self.rx.intakes.values_list("planned_at", "actual_at")), [(PLAN, PLAN)]
        )
        self.assertEqual(self.row.corrections.get().previous_actual_at, ACTUAL)

    def test_shared_report_uses_explicit_zone_on_both_sides_of_midnight(self):
        schedule.mark(self.row.pk, self.member, "taken", ACTUAL)
        self.pet.observations.create(author=self.member, observed_at=ACTUAL, note="Наблюдение")
        query = {"start_date": PREVIOUS, "end_date": PREVIOUS, "report_zone": MOSCOW}
        for user in (self.owner, self.member):
            self.client.force_login(user)
            for view in ("report", "print_report"):
                page = self.client.get(reverse(view, args=[self.pet.pk]), query)
                self.assertEqual(page.context["total"], 1)
                self.assertEqual(page.context["delay"], 3)
                self.assertEqual(page.context["timeline"][0][0], PREVIOUS)
                self.assertContains(page, "22:05")
                self.assertContains(page, "20.12.2026 22:08")
                self.assertContains(page, "Москва")
            page = self.client.get(
                reverse("report", args=[self.pet.pk]), {**query, "report_zone": LEGACY_ZONE}
            )
            self.assertEqual(page.context["timeline"], [])
        self.client.force_login(self.owner)
        for ext in ("csv", "xlsx", "pdf", "docx"):
            response = self.client.get(reverse("export_report", args=[self.pet.pk, ext]), query)
            body = b"".join(response.streaming_content)
            if ext == "csv":
                rows = list(csv.DictReader(StringIO(body.decode("utf-8-sig")), delimiter=";"))
                self.assertEqual(rows[0]["План"], "2026-12-20T22:05:00+03:00")
                self.assertEqual(rows[1]["Наблюдение"], "2026-12-20T22:08:00+03:00")
                self.assertIn("Москва", rows[0].values())
            elif ext == "xlsx":
                with ZipFile(BytesIO(body)) as book:
                    info = {r["A"]: r.get("B") for r in read_sheet(book, 1)}
                    self.assertEqual(info["Время"], "Москва")
                    plan = float(next(read_sheet(book, 4))["A"])
                    self.assertAlmostEqual(plan % 1, (22 * 60 + 5) / 1440)
            else:
                text = document_text(ext, body)
                self.assertIn("Москва", text)
                self.assertIn("22:05", text)
                self.assertIn("22:08", text)

    def test_weight_fold_uses_utc_coordinates_and_local_labels(self):
        day = date(2026, 10, 25)
        times = [
            datetime(2026, 10, 25, h, m, tzinfo=UTC)
            for h, m in [(0, 10), (0, 50), (1, 10), (2, 30)]
        ]
        for i, at in enumerate(times):
            self.pet.observations.create(author=self.member, observed_at=at, weight_kg=4 + i / 10)
        query = {"start_date": day, "end_date": day, "report_zone": BERLIN}
        labels = ["02:10 UTC+0200", "02:50 UTC+0200", "02:10 UTC+0100"]
        for view in ("report", "print_report"):
            page = self.client.get(reverse(view, args=[self.pet.pk]), query)
            trace = page.context["charts"]["weight"][0]
            self.assertEqual(list(map(datetime.fromisoformat, trace["x"])), times)
            self.assertEqual([x[11:] for x in trace["customdata"][:3]], labels)
            for label in labels:
                self.assertContains(page, label)

        def download(ext):
            response = self.client.get(reverse("export_report", args=[self.pet.pk, ext]), query)
            return BytesIO(b"".join(response.streaming_content))

        import csv
        from io import StringIO

        csv_rows = csv.DictReader(
            StringIO(download("csv").getvalue().decode("utf-8-sig")), delimiter=";"
        )
        self.assertEqual(
            [datetime.fromisoformat(r["Наблюдение"]) for r in csv_rows if r["Наблюдение"]][:3],
            times[:3],
        )
        with ZipFile(download("xlsx")) as book:
            stamps = [float(r["G"]) for r in read_sheet(book, 5)]
            self.assertTrue(all(b > a for a, b in pairwise(stamps)))
            rows = list(read_sheet(book, 7))
            xs = [float(row["A"]) for row in rows]
            self.assertTrue(all(b > a for a, b in pairwise(xs)))
            self.assertAlmostEqual((xs[2] - xs[1]) * 1440, 20)
            self.assertEqual([row["C"][11:] for row in rows[:3]], labels)
            self.assertIn(b"UTC", book.read("xl/charts/chart1.xml"))
        for ext in ("pdf", "docx"):
            with patch.object(
                ImageDraw.ImageDraw, "text", autospec=True, side_effect=ImageDraw.ImageDraw.text
            ) as draw:
                self.assertTrue(download(ext).getvalue())
                printed = [c.args[2] for c in draw.call_args_list]
                self.assertEqual(printed.count("02:10"), 2)
                self.assertIn("UTC+0200", printed)
                self.assertIn("UTC+0100", printed)

    def test_weight_elapsed_minutes_across_spring_gap_and_normal_day(self):
        with timezone.override(BERLIN):
            for day in (28, 29):
                start = datetime(2026, 3, day, 0, 50, tzinfo=UTC)
                notes = [
                    self.pet.observations.create(
                        author=self.member, observed_at=start + timedelta(minutes=i), weight_kg=4
                    )
                    for i in (0, 20)
                ]
                trace = weight_chart(notes)["weight"][0]
                a, b = map(datetime.fromisoformat, trace["x"])
                self.assertEqual(b - a, timedelta(minutes=20))
                self.assertTrue(trace["customdata"][1].endswith("03:10" if day == 29 else "02:10"))

    def test_russian_labels_and_saved_alias(self):
        for key, label in ZONE_CHOICES:
            self.assertRegex(label, "[А-Яа-яЁё]", key)
            self.assertNotIn("/", label)
        self.assertEqual(zone_name("Etc/GMT-5"), "Фиксированное время UTC+05:00")
        self.assertEqual(zone_name("Etc/GMT+3"), "Фиксированное время UTC-03:00")
        self.assertEqual(zone_name("America/New_York"), "Нью-Йорк")
        form = ZoneForm(initial={"zone": "W-SU"})
        self.assertIn('value="W-SU" selected', str(form["zone"]))
        self.assertEqual(str(form["zone"]).count("Москва · Россия"), 1)
        self.assertTrue(ZoneForm({"zone": "W-SU"}).is_valid())

    def test_invalid_zone_stale_form_and_course_zone(self):
        response = self.client.post(reverse("time_settings"), {"zone": "../../invalid"})
        self.assertIn("zone", response.context["form"].errors)
        self.assertEqual(TimePreference.objects.get(user=self.member).zone, MOSCOW)
        bad = self.client.get(
            reverse("export_report", args=[self.pet.pk, "csv"]), {"report_zone": "Bad/Zone"}
        )
        self.assertEqual(bad.status_code, 400)
        self.change_zone(BERLIN)
        stale = self.client.post(
            reverse("intake", args=[self.row.pk]),
            {"view_zone": MOSCOW, "status": "taken", "actual_at": "2026-12-20T20:05"},
        )
        self.assertEqual(stale.status_code, 409)
        self.row.refresh_from_db()
        self.assertIsNone(self.row.actual_at)
        self.client.force_login(self.owner)
        self.change_zone(MOSCOW)
        url = reverse("new_course", args=[self.pet.pk])
        self.assertEqual(self.client.get(url).context["form"]["schedule_zone"].value(), MOSCOW)
        data = {
            "submission_id": uuid4(),
            "title": "Новый",
            "start_date": PREVIOUS,
            "end_date": DAY,
            "schedule_zone": BERLIN,
        }
        self.assertEqual(self.client.post(url, data).status_code, 302)
        new = self.pet.courses.get(title="Новый")
        self.assertEqual(new.schedule_zone, BERLIN)
        self.assertContains(self.client.get(reverse("new_rx", args=[new.pk])), "Берлин")
        self.assertEqual(
            self.client.get(reverse("rx", args=[self.rx.pk])).context["preview"]["first"], PLAN
        )


class SeasonalTimeTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner")
        self.client.force_login(self.owner)
        pet = self.owner.pets.create(name="Луна", species="cat")
        self.course = pet.courses.create(
            title="Весна",
            start_date=date(2026, 3, 1),
            end_date=date(2026, 11, 1),
            schedule_zone=BERLIN,
        )

    def draft(self, start, end, hour, kind="daily", interval=None):
        rx = self.course.prescriptions.create(
            start_date=start, end_date=end, schedule=kind, interval=interval
        )
        rx.slots.create(weekday=0, local_time=hour)
        return rx

    def publish(self, rx):
        schedule.publish(rx.pk, user=self.owner, expected_version=schedule.preview_version(rx))
        return list(rx.intakes.values_list("planned_at", flat=True))

    def test_calendar_repeats_and_elapsed_hours_across_both_transitions(self):
        for day, hours in ((date(2026, 3, 29), 23), (date(2026, 10, 25), 25)):
            prior = day - timedelta(days=1)
            daily = self.publish(self.draft(prior, day, time(8)))
            self.assertEqual(daily[1] - daily[0], timedelta(hours=hours))
            zone = ZoneInfo(BERLIN)
            self.assertEqual([at.astimezone(zone).hour for at in daily], [8, 8])
            hourly = self.publish(self.draft(day, day, time.min, "hours", 1))
            self.assertEqual(len(hourly), hours)
            self.assertEqual(len(set(hourly)), hours)
            self.assertTrue(all(b - a == timedelta(hours=1) for a, b in pairwise(hourly)))
            self.assertEqual(sum(at.astimezone(zone).hour == 2 for at in hourly), hours - 23)
        TimePreference.objects.create(user=self.owner, zone=BERLIN)
        page = self.client.get(reverse("calendar"), {"date": "2026-10-25", "mode": "day"})
        for offset in ("+0200", "+0100"):
            self.assertContains(page, "02:00 UTC" + offset)

    def test_gap_and_fold_are_rejected_for_inputs_and_interior_slots(self):
        for day in (date(2026, 3, 29), date(2026, 10, 25)):
            rx = self.draft(day - timedelta(days=1), day + timedelta(days=1), time(2, 30))
            with self.assertRaisesMessage(ValidationError, "перевода часов"):
                self.publish(rx)
            self.assertFalse(rx.intakes.exists())
            self.assertContains(self.client.get(reverse("rx", args=[rx.pk])), "перевода часов")
            with timezone.override(BERLIN):
                value = f"{day}T02:30"
                form = MarkForm({"actual_at": value, "status": "taken"})
                self.assertTrue(form.has_error("actual_at", "ambiguous_timezone"))
                note = ObservationForm(
                    {"observed_at": value, "note": "Тест", "submission_id": uuid4()}
                )
                self.assertTrue(note.has_error("observed_at", "ambiguous_timezone"))
                for errors in (note.errors, form.errors):
                    self.assertIn("Берлин", str(errors))
                    self.assertNotIn(BERLIN, str(errors))
        apia = ZoneInfo("Pacific/Apia")
        self.assertEqual(
            schedule.midnight(date(2011, 12, 30), apia), schedule.midnight(date(2011, 12, 31), apia)
        )
