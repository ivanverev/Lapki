from datetime import time, timedelta
from unittest.mock import patch

from django.urls import reverse

from pets.models import TimePreference
from treatment.models import Intake
from treatment.services import schedule

from . import accounts, delivery, telegram
from .models import Digest, DispatchStatus, FamilyRule, Reminder
from .tests import AT, ReminderTestCase


class RecoveryTests(ReminderTestCase):
    def before_outage(self):
        account = self.connect()
        self.clock.return_value = AT - timedelta(minutes=1)
        delivery.dispatch()
        return account

    def test_resume_after_sixteen_minutes(self):
        self.before_outage()
        self.clock.return_value = AT + timedelta(minutes=16)
        delivery.dispatch()
        delivery.dispatch()
        self.api.assert_not_called()
        self.assertEqual(Reminder.objects.count(), 1)
        job = Reminder.objects.get()
        self.assertEqual(job.state, "expired")
        self.assertEqual(job.due_at, AT)
        self.assertIsNone(job.sent_at)
        self.assertEqual(job.attempts, 0)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "planned")
        page = self.client.get(self.url)
        self.assertContains(page, "Пропущенные отправки · 1")
        self.assertContains(page, "21.12.2026 00:05 · Напоминание")
        self.assertContains(page, "Приём 21.12.2026 00:05 · Без отметки")
        self.assertNotContains(page, "не удалось отправить")
        self.assertNotContains(page, "не хватает данных")
        link = f"{reverse('calendar')}?mode=day&date=2026-12-21&pet={self.pet.pk}"
        self.assertContains(page, link.replace("&", "&amp;"))
        self.assertContains(self.client.get(link), self.pet.name.replace("&", "&amp;"))
        schedule.mark(self.row.pk, self.owner, "taken", AT)
        page = self.client.get(self.url)
        self.assertContains(page, "Приём 21.12.2026 00:05 · Выполнен")
        self.assertContains(page, "Пропущенные отправки · 1")

    def test_deadline_is_inclusive_to_the_second(self):
        self.before_outage()
        for seconds, state in [(899, "sent"), (900, "sent"), (901, "expired")]:
            with self.subTest(seconds=seconds):
                self.clock.return_value = AT + timedelta(seconds=seconds)
                delivery.dispatch()
                job = Reminder.objects.get()
                self.assertEqual(job.state, state)
                self.assertEqual(job.sent_at, self.clock.return_value if state == "sent" else None)
                self.assertEqual(job.message_id, 88 if state == "sent" else None)
                delivery.dispatch()
                self.assertEqual(len(self.received()), int(state == "sent"))
                Reminder.objects.all().delete()
                self.api.reset_mock()

    def digest_outage(self, when=time(0, 5)):
        account = self.connect()
        self.clock.return_value = AT - timedelta(minutes=1)
        account.morning_time = when
        account.save()
        delivery.dispatch()
        return account

    def test_digest_deadline_and_idempotent_recovery(self):
        self.digest_outage()
        for seconds in (899, 900, 901):
            with self.subTest(seconds=seconds):
                self.clock.return_value = AT + timedelta(seconds=seconds)
                delivery.dispatch()
                delivery.dispatch()
                job = Digest.objects.get()
                self.assertEqual(job.state, "expired" if seconds > 900 else "sent")
                self.assertEqual(job.attempts, int(seconds <= 900))
                self.assertEqual(job.due_at, AT)
                Digest.objects.all().delete()
                DispatchStatus.objects.update(checked_at=AT - timedelta(minutes=1))
                self.api.reset_mock()

    def test_digest_crosses_local_midnight_before_deadline(self):
        account = self.connect()
        TimePreference.objects.create(user=self.owner, zone="Asia/Yekaterinburg")
        self.clock.return_value = AT + timedelta(hours=23, minutes=49)
        account.morning_time = time(23, 55)
        account.save()
        delivery.dispatch()
        self.clock.return_value = AT + timedelta(days=1, minutes=-4)
        delivery.dispatch()
        self.assertEqual(Digest.objects.get().state, "expired")

    def test_change_zone_or_disable_mid_window_is_not_a_miss(self):
        account = self.digest_outage()
        self.clock.return_value = AT + timedelta(minutes=2)
        TimePreference.objects.create(user=self.owner, zone="Europe/Moscow")
        account.morning_time = None
        account.save(update_fields=["morning_time"])
        self.clock.return_value = AT + timedelta(minutes=16)
        delivery.dispatch()
        self.assertFalse(Digest.objects.exists())

    def test_pause_after_expiry_keeps_digest_and_earlier_zone(self):
        account = self.digest_outage()
        self.clock.return_value = AT + timedelta(minutes=16)
        accounts.set_enabled(account, False)
        TimePreference.objects.create(user=self.owner, zone="Europe/Moscow")
        delivery.dispatch()
        self.assertEqual(Digest.objects.get().state, "expired")
        self.api.assert_not_called()

    def test_empty_digest_and_subscription_after_due_are_not_misses(self):
        account = self.digest_outage()
        account.subscriptions.update(started_at=AT + timedelta(seconds=1))
        self.clock.return_value = AT + timedelta(minutes=16)
        delivery.dispatch()
        self.assertFalse(Digest.objects.exists())
        self.clock.return_value += timedelta(days=1)
        delivery.dispatch()
        self.assertFalse(Digest.objects.exists())

    def test_confirmation_correction_and_undo_do_not_resend(self):
        from . import bot
        from .tests import callback

        job = self.send()
        bot.handle_update(callback(job, "taken", 10))
        bot.handle_update(callback(job, "confirm_taken", 11))
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "taken")
        self.assertTrue(
            schedule.correct_mark(
                self.row.pk, self.owner, revision=0, status="skipped", reason="Уточнение"
            )
        )
        self.assertTrue(
            schedule.undo_mark(self.row.pk, self.owner, revision=1, reason="Перепроверка")
        )
        delivery.dispatch()
        bot.handle_update(callback(job, "confirm_taken", 11))
        delivery.dispatch()
        self.row.refresh_from_db()
        self.assertEqual((self.row.status, self.row.revision), ("planned", 2))
        self.assertEqual(len(self.received()), 1)
        self.assertEqual(Reminder.objects.count(), 1)

    def test_window_closes_while_rendering_before_the_api_call(self):
        self.before_outage()
        self.clock.return_value = AT + delivery.GRACE

        def render(item):
            self.clock.return_value += timedelta(seconds=1)
            return "card", []

        with patch.object(delivery.messages, "card", side_effect=render):
            delivery.dispatch()
        self.api.assert_not_called()
        job = Reminder.objects.get()
        self.assertEqual(job.state, "expired")
        self.assertEqual(job.attempts, 0)

    def test_first_run_shows_unknown_interval_without_inventing_a_miss(self):
        self.connect()
        self.clock.return_value = AT + timedelta(minutes=16)
        delivery.dispatch()
        self.clock.return_value += timedelta(minutes=1)
        delivery.dispatch()
        self.api.assert_not_called()
        self.assertFalse(Reminder.objects.exists())
        page = self.client.get(self.url)
        self.assertContains(page, "С 20.12.2026 23:05 по 21.12.2026 00:06 не хватает данных")
        self.assertNotContains(page, "Пропущенные отправки")

    def test_existing_job_survives_first_run_and_button_timeout(self):
        self.connect()
        delivery.enqueue(AT)
        pk = Reminder.objects.get().pk
        self.clock.return_value = AT + timedelta(hours=13)
        delivery.dispatch()
        self.assertEqual(Reminder.objects.get().pk, pk)
        self.assertEqual(Reminder.objects.get().state, "expired")
        self.api.assert_not_called()

    def test_pause_during_outage_keeps_prior_miss_but_excludes_paused_intake(self):
        account = self.before_outage()
        self.clock.return_value = AT + timedelta(hours=1)
        accounts.set_enabled(account, False)
        self.clock.return_value = AT + timedelta(hours=9)
        accounts.set_enabled(account, True)
        delivery.dispatch()
        self.assertEqual(Reminder.objects.get().due_at, AT)
        self.assertNotContains(self.client.get(self.url), "не хватает данных")
        self.api.assert_not_called()

    def test_pause_before_due_then_resume_does_not_create_a_miss(self):
        account = self.before_outage()
        accounts.set_enabled(account, False)
        self.clock.return_value = AT + timedelta(minutes=1)
        accounts.set_enabled(account, True)
        self.clock.return_value += timedelta(minutes=16)
        delivery.dispatch()
        self.assertFalse(Reminder.objects.exists())
        self.assertNotContains(self.client.get(self.url), "не хватает данных")

    def test_late_subscription_and_late_family_access(self):
        account = self.before_outage()
        account.subscriptions.update(started_at=AT + timedelta(seconds=1))
        self.connect(family=True)
        self.access.created_at = AT + timedelta(seconds=1)
        self.access.save(update_fields=["created_at"])
        self.clock.return_value = AT + timedelta(minutes=16)
        delivery.dispatch()
        self.assertFalse(Reminder.objects.exists())
        self.assertNotContains(self.client.get(self.url), "Пропущенные отправки")

    def test_closed_prescription_and_completed_intake_are_excluded(self):
        self.before_outage()
        self.clock.return_value = AT + timedelta(minutes=2)
        schedule.mark(self.row.pk, self.owner, "taken", AT)
        self.clock.return_value += timedelta(minutes=15)
        delivery.dispatch()
        self.assertFalse(Reminder.objects.exists())
        self.clock.return_value = AT + timedelta(hours=8, minutes=1)
        schedule.close(self.rx.pk)
        self.clock.return_value += timedelta(minutes=16)
        delivery.dispatch()
        self.assertFalse(Reminder.objects.exists())
        self.api.assert_not_called()

    def test_unqueued_backup_uses_its_own_deadline_and_revocation_hides_history(self):
        primary = self.before_outage()
        backup = self.connect(family=True)
        FamilyRule.objects.create(
            pet=self.pet,
            responsible=primary.subscriptions.get(),
            backup=backup.subscriptions.get(),
            started_at=self.clock.return_value,
            delay_minutes=30,
        )
        self.clock.return_value = AT + timedelta(minutes=46)
        delivery.dispatch()
        self.api.assert_not_called()
        self.assertCountEqual(
            Reminder.objects.filter(state="expired").values_list("due_at", flat=True),
            [AT, AT + timedelta(minutes=30)],
        )
        self.client.force_login(self.family)
        page = self.client.get(self.url)
        self.assertContains(page, "00:35 · Семейное уведомление")
        self.assertContains(page, "Пропущенные отправки · 1")
        self.access.delete()
        page = self.client.get(self.url)
        self.assertNotContains(page, "Пропущенные отправки")
        self.assertNotContains(page, "00:35")
        self.assertNotContains(page, "Луна")

    def test_repeat_window_starts_at_repeat_time(self):
        account = self.connect()
        accounts.set_repeat(account, 30, True)
        delivery.dispatch()
        self.clock.return_value = AT + timedelta(minutes=16)
        delivery.dispatch()
        self.assertEqual(Reminder.objects.get(repeat=True).state, "pending")
        self.clock.return_value = AT + timedelta(minutes=45, seconds=1)
        delivery.dispatch()
        self.assertEqual(Reminder.objects.get(repeat=True).state, "expired")
        self.assertContains(self.client.get(self.url), "00:35 · Повтор")
        self.assertEqual(len(self.received()), 1)

    def test_api_failure_is_not_an_unattempted_send(self):
        self.connect()
        self.api.side_effect = telegram.TelegramError(503)
        with self.assertLogs("reminders.delivery", level="WARNING"):
            delivery.dispatch()
        self.clock.return_value += timedelta(minutes=16)
        delivery.dispatch()
        page = self.client.get(self.url)
        self.assertContains(page, "не удалось отправить напоминание")
        self.assertNotContains(page, "Пропущенные отправки")
        self.assertEqual(Reminder.objects.get().state, "failed")
        self.assertEqual(len(self.received()), 1)

    @patch.object(delivery, "BATCH_SIZE", 1)
    def test_recovery_resumes_at_same_deadline_and_prioritizes_live_jobs(self):
        self.before_outage()
        self.connect(family=True)
        self.clock.return_value = AT + timedelta(hours=8)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)
        self.assertEqual(Reminder.objects.filter(state="expired").count(), 1)
        self.assertContains(self.client.get(self.url), "Проверяем окна отправки")
        delivery.dispatch()
        delivery.dispatch()
        self.assertEqual(len(self.received()), 2)
        self.assertEqual(Reminder.objects.filter(state="expired").count(), 2)
        self.assertNotContains(self.client.get(self.url), "Проверяем окна отправки")

    def test_long_gap_resumes_after_rollback_and_covers_days_beyond_button_ttl(self):
        self.before_outage()
        later = AT + timedelta(days=1, hours=2)
        Intake.objects.create(prescription=self.rx, planned_at=later)
        self.clock.return_value = AT + timedelta(days=2, hours=4)
        before = DispatchStatus.objects.get().checked_at
        with (
            patch.object(DispatchStatus, "save", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            delivery.dispatch()
        self.assertFalse(Reminder.objects.exists())
        self.assertEqual(DispatchStatus.objects.get().checked_at, before)
        delivery.dispatch()
        self.assertEqual(DispatchStatus.objects.get().recovery_from, before + timedelta(days=1))
        self.assertEqual(Reminder.objects.filter(state="expired").count(), 2)
        delivery.dispatch()
        delivery.dispatch()
        self.assertEqual(Reminder.objects.filter(state="expired").count(), 3)
        self.assertEqual(DispatchStatus.objects.get().recovery_from, self.clock.return_value)
        self.api.assert_not_called()
