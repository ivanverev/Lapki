from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse

from treatment.models import Intake
from treatment.services import schedule
from treatment.services.calendar import daily_summary
from treatment.services.reporting import build_report

from . import bot, delivery, digests
from .models import Digest, Reminder
from .tests import AT, DAY, ReminderTestCase


class IntakeRulesTests(ReminderTestCase):
    def test_decision_table_and_querysets_at_one_instant(self):
        # Expected sets are independent of both implementations.
        # Marking and correction assume the viewer already has access to the pet.
        table = {
            "active": {
                "future": "calendar plan upcoming",
                "due": "calendar plan report mark bell notify",
                "taken": "calendar plan report correct",
                "skipped": "calendar plan report correct",
                "cancelled": "calendar cancelled",
                "undone": "calendar plan report mark bell",
            },
            "closed": {
                "future": "calendar cancelled",
                "due": "calendar plan report mark",
                "taken": "calendar plan report correct",
                "skipped": "calendar plan report correct",
                "cancelled": "calendar cancelled",
                "undone": "calendar plan report mark",
            },
            "deleted": {
                "future": "",
                "due": "",
                "taken": "archive",
                "skipped": "archive",
                "cancelled": "",
                "undone": "archive",
            },
            "draft": {"due": ""},
        }
        expected = {}
        for stage, cases in table.items():
            course = self.pet.courses.create(
                title=stage,
                start_date=DAY,
                end_date=DAY,
                deleted_at=AT if stage == "deleted" else None,
            )
            for event, flags in cases.items():
                rx = course.prescriptions.create(
                    start_date=DAY,
                    end_date=DAY,
                    medicine_name=event,
                    published_at=None if stage == "draft" else AT - timedelta(hours=1),
                    closed_at=AT if stage == "closed" else None,
                )
                marked = event in ("taken", "skipped")
                # Also exercise a stale planned row beyond the closure boundary.
                status = event if marked or event == "cancelled" else "planned"
                row = rx.intakes.create(
                    planned_at=AT + timedelta(seconds=int(event == "future")),
                    status=status,
                    revision=int(event == "undone"),
                    actual_at=AT if event == "taken" else None,
                    marked_at=AT if marked else None,
                    marked_by=self.family if marked else None,
                )
                expected[row.pk] = (stage, event, set(flags.split()))

        rows = Intake.objects.filter(pk__in=expected)
        queries = {
            "calendar": rows.calendar(),
            "archive": rows.archived(),
            "plan": rows.plan(),
            "upcoming": rows.upcoming(AT),
            "report": rows.elapsed(AT),
            "mark": rows.due(AT),
            "bell": rows.open_due(AT),
            "correct": rows.correctable_by(self.owner, AT),
            "cancelled": rows.cancelled(),
            "notify": delivery.notification_intakes(AT).filter(pk__in=expected),
        }
        selected = {flag: set(q.values_list("pk", flat=True)) for flag, q in queries.items()}
        self.assertFalse(rows.correctable_by(self.family, AT).exists())
        objects = list(rows.select_related("prescription__course__pet"))
        with (
            self.assertNumQueries(0),
            patch("django.utils.timezone.now", side_effect=AssertionError),
        ):
            for row in objects:
                stage, event, flags = expected[row.pk]
                with self.subTest(stage=stage, event=event):
                    predicates = {
                        "calendar": row.in_calendar,
                        "archive": row.in_archive,
                        "plan": row.in_plan,
                        "upcoming": row.in_plan and row.state_at(AT) == "upcoming",
                        "report": row.counts_at(AT),
                        "mark": row.can_mark_at(AT),
                        "bell": row.open_due_at(AT),
                        "correct": row.can_correct(self.owner, AT),
                        "cancelled": row.in_calendar and row.state_at(AT) == "cancelled",
                        "notify": delivery.actionable(row, AT),
                    }
                    self.assertFalse(row.can_correct(self.family, AT))
                    self.assertEqual({k for k, yes in predicates.items() if yes}, flags)
                    self.assertEqual({k for k, ids in selected.items() if row.pk in ids}, flags)

    def test_exact_closure_preserves_site_mark_and_digest_but_stops_delivery(self):
        account = self.connect(family=True)
        self.client.force_login(self.family)
        state_url = reverse("intake_state", args=[self.row.pk])
        version = self.client.get(state_url).json()["version"]
        delivery.enqueue(AT)
        self.assertTrue(Reminder.objects.filter(state=Reminder.State.PENDING).exists())
        schedule.close(self.rx.pk)
        delivery.dispatch()
        self.assertFalse(self.received())
        self.assertEqual(self.rx.intakes.last().status, "cancelled")
        page = self.client.get(reverse("today"))
        self.assertEqual((page.context["due"], page.context["due_count"]), (1, 0))
        self.assertContains(page, "По закрытым назначениям")
        self.assertNotContains(page, 'class="bell-count"')
        self.assertNotContains(self.client.get(self.url), "Сегодня без отметки · 1")
        params = {"date": DAY, "mode": "day", "status": "due"}
        day = self.client.get(reverse("calendar"), params)
        self.assertEqual(day.context["days"][DAY], [self.row])
        self.assertIn("Назначение закрыто", bot.today(account)[0])
        job = Digest(account=account, day=DAY, kind="evening", due_at=AT)
        self.assertIn("Выполнено 0 из 1", digests.content(job, AT)[0])
        detail = reverse("intake", args=[self.row.pk])
        self.assertContains(self.client.get(detail), "Назначение закрыто")
        snapshot = self.client.get(state_url, headers={"X-Intake-Version": version}).json()
        self.assertTrue(snapshot["can_mark"])
        self.assertIn("Назначение закрыто", snapshot["html"])
        self.assertNotIn('class="bell-count"', snapshot["html"])
        self.assertEqual(self.client.post(detail, {"status": "skipped"}).status_code, 302)
        self.assertTrue(
            schedule.correct_mark(
                self.row.pk,
                self.owner,
                revision=0,
                status="taken",
                actual_at=AT,
                reason="Уточнение",
            )
        )
        self.assertIn("Выполнено 1 из 1", digests.content(job, AT)[0])
        self.assertEqual(build_report(self.pet, DAY, DAY)["percent"], 100)
        self.assertTrue(schedule.undo_mark(self.row.pk, self.owner, revision=1, reason="Ошибка"))
        self.assertTrue(schedule.mark(self.row.pk, self.family, "skipped", revision=2))

    def test_full_plan_and_elapsed_counts_have_different_denominators(self):
        earlier = self.rx.intakes.create(planned_at=AT - timedelta(minutes=1))
        for row in [earlier, self.row]:
            self.assertTrue(schedule.mark(row.pk, self.owner, "taken", AT))
        self.rx.intakes.create(status="cancelled", planned_at=AT - timedelta(minutes=2))
        page = self.client.get(reverse("today"))
        self.assertContains(page, "Выполнено по плану дня")
        self.assertContains(page, "2 из 3")
        self.assertContains(page, "Выполнено из наступивших")
        self.assertContains(page, "2 из 2")
        self.assertEqual(page.context["by_medicine"][0]["total"], 3)
        report = build_report(self.pet, DAY, DAY)
        self.assertEqual((report["total"], report["percent"]), (2, 100))
        lines = list(digests.statistics(self.rx.intakes.all(), False, AT))
        self.assertIn("Выполнено 2 из 2 (100%)", lines[0])
        self.assertIn("Предстоит сегодня · 1", lines)

    def test_midnight_and_exact_due_time_without_subscription(self):
        midnight = schedule.midnight(DAY)
        tick = timedelta(microseconds=1)
        for at in (midnight - tick, midnight, midnight + timedelta(days=1)):
            self.rx.intakes.create(planned_at=at)
        for now, total, due in (
            (midnight - tick, 1, 1),
            (midnight, 3, 1),
            (AT - tick, 3, 1),
            (AT, 3, 2),
            (midnight + timedelta(days=1), 1, 1),
        ):
            with self.subTest(now=now):
                self.clock.return_value = now
                page = self.client.get(reverse("today"))
                self.assertEqual((page.context["total"], page.context["due"]), (total, due))
                self.assertEqual(page.context["due_count"], due)
                self.assertEqual(self.client.get(self.url).context["due_count"], due)
                self.assertEqual(page.content.count(b'data-status="due"'), due)
                self.assertEqual(daily_summary(self.owner, now)["elapsed"], due)
                delivery.enqueue(now)
                self.assertFalse(Reminder.objects.exists())

    def test_publication_and_button_boundaries(self):
        tick = timedelta(microseconds=1)
        for now, allowed in (
            (AT - tick, False),
            (AT, True),
            (AT + delivery.BUTTON_TTL - tick, True),
            (AT + delivery.BUTTON_TTL, False),
        ):
            with self.subTest(now=now):
                self.assertEqual(delivery.actionable(self.row, now), allowed)
                self.assertEqual(
                    delivery.notification_intakes(now).filter(pk=self.row.pk).exists(), allowed
                )
        self.rx.published_at = AT + tick
        self.rx.save(update_fields=["published_at"])
        self.row.refresh_from_db()
        self.assertTrue(self.row.can_mark_at(AT + tick))
        self.assertFalse(delivery.actionable(self.row, AT + tick))
        self.assertFalse(delivery.notification_intakes(AT + tick).exists())

    def test_unsubscribed_family_can_mark_until_access_revocation(self):
        account = self.connect(family=True)
        self.client.force_login(self.family)
        job = Digest(account=account, day=DAY, kind="morning", due_at=AT)
        self.assertIsNotNone(digests.content(job, AT))
        account.subscriptions.all().delete()
        self.assertIsNone(digests.content(job, AT))
        self.assertEqual(self.client.get(self.url).context["due_count"], 1)
        self.assertTrue(schedule.mark(self.row.pk, self.family, "skipped"))
        self.assertTrue(schedule.undo_mark(self.row.pk, self.owner, revision=0, reason="Ошибка"))
        self.assertEqual(self.client.get(self.url).context["due_count"], 1)
        self.access.delete()
        self.assertEqual(self.client.get(self.url).context["due_count"], 0)
        self.assertEqual(self.client.get(reverse("today")).context["rows"], [])
        self.assertFalse(schedule.mark(self.row.pk, self.family, "skipped", revision=1))
        self.assertEqual(self.client.get(reverse("intake", args=[self.row.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("report", args=[self.pet.pk])).status_code, 404)

    def test_deleted_course_keeps_undone_history_read_only_until_access_is_revoked(self):
        account = self.connect(family=True)
        self.assertTrue(schedule.mark(self.row.pk, self.family, "skipped"))
        self.assertTrue(schedule.undo_mark(self.row.pk, self.owner, revision=0, reason="Ошибка"))
        future = self.rx.intakes.last()
        response = self.client.post(
            reverse("delete_course", args=[self.course.pk]),
            {
                "confirm": "delete",
                "history": "yes",
                "version": schedule.deletion_version(self.course),
            },
        )
        self.assertEqual(response.json(), {"due": 0})
        self.client.force_login(self.family)
        job = Digest(account=account, day=DAY, kind="evening", due_at=AT)
        self.assertIsNone(digests.content(job, AT))
        self.assertEqual(build_report(self.pet, DAY, DAY)["total"], 0)
        self.assertEqual(self.client.get(reverse("today")).context["rows"], [])
        archive = reverse("archived_history", args=[self.pet.pk])
        self.assertEqual(list(self.client.get(archive).context["page"]), [self.row])
        url = reverse("intake", args=[self.row.pk])
        self.assertContains(self.client.get(url), "Ошибка")
        self.assertEqual(
            self.client.post(url, {"status": "skipped", "revision": 1}).status_code, 404
        )
        self.assertEqual(self.client.get(reverse("intake", args=[future.pk])).status_code, 404)
        self.access.delete()
        for path in (url, archive):
            self.assertEqual(self.client.get(path).status_code, 404)
