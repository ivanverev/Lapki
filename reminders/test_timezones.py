from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.urls import reverse
from django.utils import timezone

from pets.models import TimePreference
from treatment.services import schedule

from . import bot, delivery, digests
from .models import Digest, Reminder
from .tests import AT, DAY, ReminderTestCase, callback

MOSCOW = "Europe/Moscow"


class TelegramZoneTests(ReminderTestCase):
    def setUp(self):
        super().setUp()
        self.primary = self.connect()
        self.backup = self.connect(family=True)
        TimePreference.objects.create(user=self.family, zone=MOSCOW)

    def test_same_intake_different_chat_days_and_receipts(self):
        with timezone.override("America/New_York"):
            delivery.dispatch()
            for chat, zone, day, hour in (
                (1001, "Екатеринбург", "21.12", "00:05"),
                (2002, "Москва", "20.12", "22:05"),
            ):
                card = next(m["text"] for m in self.received() if m["chat_id"] == chat)
                self.assertIn(f"{day}, {hour} ({zone})", card)
                text = bot.command_reply(chat, {}, "/today")[0]
                self.assertIn(day, text)
                self.assertIn(hour, text)
                self.assertIn(zone, text)
                self.assertIn(zone, bot.command_reply(chat, {}, "/settings")[0])
            self.assertEqual(timezone.get_current_timezone_name(), "America/New_York")
        item = Reminder.objects.get(subscription__account=self.backup)
        bot.handle_update(callback(item, "taken", 1))
        bot.handle_update(callback(item, "confirm_taken", 2))
        self.row.refresh_from_db()
        self.assertEqual(self.row.actual_at, AT.astimezone(UTC))
        self.assertIn("20.12, 22:05", self.received("editMessageText")[-1]["text"])
        delivery.dispatch()
        edits = self.received("editMessageText")
        self.assertTrue(any(m["chat_id"] == 1001 and "21.12, 00:05" in m["text"] for m in edits))
        self.assertEqual(len(self.received()), 2)

    def test_delayed_family_card_uses_backup_zone_once(self):
        self.client.post(
            reverse("family_settings", args=[self.pet.pk]),
            {
                "rule_version": self.client.get(
                    reverse("family_settings", args=[self.pet.pk])
                ).context["rule_version"],
                "responsible": self.primary.subscriptions.get().pk,
                "backup": self.backup.subscriptions.get().pk,
                "delay_minutes": 30,
            },
        )
        delivery.dispatch()
        self.assertIn("Екатеринбург", self.received()[0]["text"])
        self.clock.return_value += timedelta(minutes=30)
        delivery.dispatch()
        self.assertIn("20.12, 22:05 (Москва)", self.received()[-1]["text"])
        self.client.force_login(self.family)
        self.client.post(reverse("time_settings"), {"zone": "Europe/Berlin"})
        delivery.dispatch()
        self.assertEqual([m["chat_id"] for m in self.received()], [1001, 2002])
        self.assertEqual(Reminder.objects.count(), 2)
        self.assertEqual(self.rx.intakes.get(pk=self.row.pk).planned_at, AT.astimezone(UTC))

    def test_digest_days_and_no_repeat_after_zone_change(self):
        self.primary.morning_time = time(0, 5)
        self.primary.save()
        self.backup.morning_time = time(22, 5)
        self.backup.save()
        digests.dispatch(AT, 10)
        self.assertEqual(
            set(Digest.objects.values_list("account_id", "day")),
            {(self.primary.pk, DAY), (self.backup.pk, DAY - timedelta(days=1))},
        )
        cards = {m["chat_id"]: m["text"] for m in self.received()}
        self.assertIn("00:05", cards[1001])
        self.assertIn("08:05", cards[1001])
        self.assertIn("22:05", cards[2002])
        self.assertNotIn("06:05", cards[2002])
        self.client.post(reverse("time_settings"), {"zone": MOSCOW})
        self.clock.return_value = AT + timedelta(hours=2)
        digests.dispatch(self.clock.return_value, 10)
        self.assertEqual(len(self.received()), 2)
        self.assertEqual(Digest.objects.count(), 2)

    def test_zone_change_before_first_attempt_releases_unsent_digest(self):
        self.primary.morning_time = time(0, 5)
        self.primary.save()
        digests.enqueue(AT)
        self.client.post(reverse("time_settings"), {"zone": MOSCOW})
        digests.dispatch(AT, 10)
        self.assertFalse(self.received())
        self.clock.return_value += timedelta(hours=2)
        digests.dispatch(self.clock.return_value, 10)
        self.assertEqual(len(self.received()), 1)
        self.assertIn("Москва", self.received()[0]["text"])
        self.assertIn("06:05", self.received()[0]["text"])

    def test_zone_change_during_render_does_not_send_old_digest(self):
        self.primary.morning_time = time(0, 5)
        self.primary.save()
        content = digests.content

        def switch(job, now):
            result = content(job, now)
            TimePreference.objects.create(user=self.owner, zone=MOSCOW)
            return result

        with patch.object(digests, "content", side_effect=switch):
            digests.dispatch(AT, 10)
        self.assertFalse(self.received())
        self.clock.return_value += timedelta(hours=2)
        digests.dispatch(self.clock.return_value, 10)
        self.assertEqual(len(self.received()), 1)

    def test_gap_skipped_and_fold_sent_only_at_first_occurrence(self):
        berlin = ZoneInfo("Europe/Berlin")
        self.assertIsNone(digests.due_time(date(2026, 3, 29), time(2, 30), berlin))
        first = datetime(2027, 10, 31, 0, 30, tzinfo=UTC)
        self.assertEqual(digests.due_time(first.date(), time(2, 30), berlin), first)
        self.client.post(reverse("time_settings"), {"zone": str(berlin)})
        self.primary.morning_time = time(2, 30)
        self.primary.save()
        self.course.end_date = first.date()
        self.course.save()
        rx = self.course.prescriptions.create(
            start_date=first.date(),
            end_date=first.date(),
            medicine_name="Б",
            dose_text="1",
            schedule="hours",
            interval=1,
        )
        rx.slots.create(weekday=0, local_time=time(5, 30))
        schedule.publish(rx.pk, user=self.owner, expected_version=schedule.preview_version(rx))
        for when in (first, first + timedelta(hours=1)):
            self.clock.return_value = when
            digests.dispatch(when, 10)
        self.assertEqual(len(self.received()), 1)
        self.assertIn("02:30 UTC+0200", self.received()[0]["text"])
        self.assertIn("02:30 UTC+0100", self.received()[0]["text"])
