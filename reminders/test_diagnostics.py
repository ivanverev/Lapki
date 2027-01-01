from datetime import time, timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.urls import reverse

from treatment.services import schedule

from . import accounts, delivery, diagnostics, digests, telegram
from .models import Digest, DispatchStatus, FamilyRule, Reminder
from .tests import AT, DAY, SETTINGS, ReminderTestCase


class DiagnosticsTests(ReminderTestCase):
    def test_morning_marks_after_save_require_review(self):
        account = self.connect()
        self.row.status = "taken"
        self.row.actual_at = AT
        self.row.marked_by = self.owner
        self.row.marked_at = AT - timedelta(seconds=1)
        self.row.save()
        job = Digest(account=account, day=DAY, kind="morning", due_at=AT)
        text = digests.content(job, AT)[0]
        self.assertIn("Проверить время", text)
        self.assertNotIn("Выполнен", text)
        self.api.assert_not_called()

    def test_first_pass_idle_and_stale_scheduler(self):
        self.connect()
        self.clock.return_value -= timedelta(minutes=10)
        self.assertContains(self.client.get(self.url), "Пока нет данных о завершении")
        delivery.dispatch()
        page = self.client.get(self.url)
        self.assertFalse(page.context["warning"])
        self.assertIsNone(page.context["last_sent"])
        self.assertEqual(page.context["completed"], self.clock.return_value)
        self.assertEqual(diagnostics.queue_summary(AT), {"pending": 0, "overdue": 0, "age": None})
        self.clock.return_value += timedelta(minutes=3)
        self.assertFalse(self.client.get(self.url).context["warning"])
        self.clock.return_value += timedelta(seconds=1)
        delivery.dispatch(maintenance=False)
        self.assertContains(self.client.get(self.url), "не завершил полный проход")
        delivery.dispatch()
        self.assertFalse(self.client.get(self.url).context["warning"])
        self.api.assert_not_called()

    def test_send_survives_aborted_pass_and_completion_is_measured_at_end(self):
        self.connect()
        with (
            patch.object(digests, "dispatch", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            delivery.dispatch()
        status = DispatchStatus.objects.get()
        self.assertEqual(status.last_sent_at, AT)
        self.assertIsNone(status.completed_at)
        self.assertIsNone(status.checked_at)
        self.assertContains(self.client.get(self.url), "Пока нет данных")

        def slow_pass(now, limit):
            self.clock.return_value += timedelta(minutes=4)

        with patch.object(digests, "dispatch", side_effect=slow_pass):
            delivery.dispatch()
        status.refresh_from_db()
        self.assertEqual(status.checked_at, AT)
        self.assertEqual(status.completed_at, self.clock.return_value)
        self.assertEqual(status.last_sent_at, AT)
        self.assertFalse(self.client.get(self.url).context["warning"])

    def test_admin_only_queue_includes_digests_but_not_edits_or_retry_delays_as_late(self):
        account = self.connect()
        url = reverse("admin:reminders_dispatchstatus_changelist")
        self.owner.is_staff = True
        self.owner.save()
        with patch.object(diagnostics, "queue_summary") as summary:
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertNotContains(self.client.get(self.url), "Самая долгая просрочка")
            summary.assert_not_called()
        self.owner.user_permissions.add(Permission.objects.get(codename="view_dispatchstatus"))
        self.assertContains(self.client.get(url), "Пока нет данных")
        job = Reminder.objects.create(
            intake=self.row, subscription=account.subscriptions.get(), due_at=AT, next_try=AT
        )
        Digest.objects.create(account=account, kind="morning", day=DAY, due_at=AT, next_try=AT)
        Digest.objects.create(
            account=account,
            kind="evening",
            day=DAY,
            due_at=AT,
            next_try=AT + timedelta(minutes=10),
            send_errors=1,
        )
        self.clock.return_value += timedelta(minutes=5)
        job.next_try = AT + timedelta(minutes=2)
        job.save()
        page = self.client.get(url)
        self.assertEqual(
            page.context["queue"], {"pending": 3, "overdue": 2, "age": timedelta(minutes=5)}
        )
        self.assertContains(page, "0 ч 5 мин 0 с")
        Reminder.objects.update(state=Reminder.State.SENT, sent_at=AT)
        Digest.objects.filter(kind="morning").update(state=Reminder.State.EXPIRED)
        self.assertEqual(
            self.client.get(url).context["queue"], {"pending": 1, "overdue": 0, "age": None}
        )

    def test_retry_success_survives_edit_error_without_leaking_payload(self):
        self.connect()
        secret = SETTINGS["TELEGRAM_BOT_TOKEN"] + " personal text"
        error = telegram.TelegramError(503)
        error.args = (secret,)
        self.api.side_effect = [
            error,
            {"message_id": 88, "text": secret},
            telegram.TelegramError(400),
        ]
        with self.assertLogs("reminders.delivery", level="WARNING") as logs:
            delivery.dispatch()
            page = self.client.get(self.url)
            self.assertContains(page, "Временная ошибка")
            self.assertIsNone(page.context["last_sent"])
            self.clock.return_value += timedelta(seconds=15)
            delivery.dispatch()
            job = Reminder.objects.get()
            self.assertEqual((job.attempts, job.send_errors), (0, 1))
            schedule.mark(self.row.pk, self.owner, "taken", AT)
            self.clock.return_value += timedelta(minutes=1)
            delivery.dispatch()
        job.refresh_from_db()
        self.assertEqual(job.send_errors, 1)
        self.assertEqual(DispatchStatus.objects.get().last_sent_at, AT + timedelta(seconds=15))
        page = self.client.get(self.url)
        self.assertContains(page, "Telegram принял сообщение после повторной попытки")
        self.assertContains(page, "Не удалось обновить карточку")
        self.assertNotContains(page, "не удалось отправить напоминание")
        self.assertNotContains(page, secret)
        for value in (SETTINGS["TELEGRAM_BOT_TOKEN"], "personal text", self.pet.name):
            self.assertNotIn(value, str(logs.output))
            self.assertNotIn(value, str(Reminder.objects.values().get()))

    def test_block_remains_visible_after_reconnect(self):
        account = self.connect()
        self.api.side_effect = telegram.TelegramError(403)
        with self.assertLogs("reminders.delivery", level="WARNING"):
            delivery.dispatch()
        accounts.set_enabled(account, True)
        self.assertContains(self.client.get(self.url), "Чат заблокирован")
        self.assertIsNone(DispatchStatus.objects.get().last_sent_at)

    def test_pause_is_not_a_missed_window(self):
        account = self.connect()
        delivery.enqueue(AT)
        self.clock.return_value += timedelta(minutes=1)
        accounts.set_enabled(account, False)
        self.clock.return_value += timedelta(minutes=16)
        accounts.set_enabled(account, True)
        delivery.dispatch()
        page = self.client.get(self.url)
        self.assertContains(page, "Напоминания были на паузе")
        self.assertNotContains(page, "Окно отправки истекло")
        self.api.assert_not_called()

    def test_digest_retry_and_acceptance_only_advance_send_time(self):
        account = self.connect()
        account.morning_time = time(0, 5)
        account.save()
        self.api.side_effect = [telegram.TelegramError(429, 60), {"message_id": 2}]
        digests.dispatch(AT, 1)
        self.assertFalse(DispatchStatus.objects.exists())
        self.clock.return_value += timedelta(minutes=1)
        digests.dispatch(self.clock.return_value, 1)
        self.assertEqual(Digest.objects.get().sent_at, self.clock.return_value)
        self.assertEqual(DispatchStatus.objects.get().last_sent_at, self.clock.return_value)
        page = self.client.get(self.url)
        self.assertContains(page, "Сводка · Утренний план")
        self.assertContains(page, "после повторной попытки")
        self.assertContains(page, "Отправка · 21.12.2026 00:06:00")
        self.assertIsNone(page.context["completed"])

    def test_missed_unqueued_digest_appears_in_history_and_family_status(self):
        account = self.connect()
        self.clock.return_value = AT - timedelta(minutes=1)
        account.morning_time = time(0, 5)
        account.save()
        delivery.dispatch()
        self.clock.return_value = AT + timedelta(minutes=16)
        delivery.dispatch()
        delivery.dispatch()
        self.assertEqual(Digest.objects.get().state, "expired")
        page = self.client.get(self.url)
        self.assertContains(page, "Сводка · Утренний план")
        self.assertContains(page, "Окно отправки истекло")
        output = StringIO()
        call_command("family_status", stdout=output)
        self.assertIn("сводка Telegram · истекло 1", output.getvalue())
        self.api.assert_not_called()

    def test_unknown_digest_before_first_pass(self):
        account = self.connect()
        account.morning_time = time(0, 5)
        account.save()
        self.clock.return_value = AT + timedelta(minutes=16)
        delivery.dispatch()
        self.assertFalse(Digest.objects.exists())
        self.assertContains(self.client.get(self.url), "не хватает данных об отправке сводок")
        output = StringIO()
        call_command("family_status", stdout=output)
        self.assertIn("не хватает данных", output.getvalue())

    def test_pause_after_digest_deadline_does_not_hide_expiry(self):
        account = self.connect()
        account.morning_time = time(0, 5)
        account.save()
        digests.enqueue(AT)
        self.clock.return_value += timedelta(minutes=16)
        accounts.set_enabled(account, False)
        digests.dispatch(self.clock.return_value, 1)
        self.assertEqual(Digest.objects.get().state, Reminder.State.EXPIRED)
        self.api.assert_not_called()

    def test_expired_digest_and_legacy_results(self):
        account = self.connect()
        account.morning_time = time(0, 5)
        account.save()
        digests.enqueue(AT)
        self.clock.return_value += timedelta(minutes=16)
        digests.dispatch(self.clock.return_value, 1)
        Digest.objects.create(
            account=account,
            day=DAY,
            kind="ending",
            due_at=AT,
            next_try=AT,
            state="sent",
            attempts=2,
            send_errors=None,
        )
        Reminder.objects.create(
            subscription=account.subscriptions.get(),
            intake=self.row,
            state="finished",
            due_at=AT,
            next_try=AT,
            send_errors=None,
        )
        page = self.client.get(self.url)
        self.assertContains(page, "Окно отправки истекло")
        self.assertContains(page, "тип неизвестен")
        self.assertContains(page, "Причина неизвестна")
        self.assertContains(page, "Время неизвестно")
        self.assertNotContains(page, "после повторной попытки")
        self.assertIsNone(page.context["last_sent"])
        self.api.assert_not_called()

    def test_personal_timeline_paginates_both_sources_and_respects_revocation(self):
        owner = self.connect()
        family = self.connect(family=True)
        rule = FamilyRule.objects.create(
            pet=self.pet,
            responsible=owner.subscriptions.get(),
            backup=family.subscriptions.get(),
            started_at=AT,
            delay_minutes=1,
        )
        accounts.set_repeat(family, 10, True)
        delivery.dispatch()
        self.clock.return_value += timedelta(minutes=1)
        delivery.dispatch()
        rule.delete()
        for n in range(10):
            due = AT - timedelta(days=n + 1)
            Digest.objects.create(
                account=owner,
                kind="weekly",
                day=DAY - timedelta(days=n + 1),
                due_at=due,
                next_try=due,
                state="sent",
                sent_at=due,
            )
        page = self.client.get(self.url, {"account": family.pk})
        self.assertContains(page, "Напоминание · основное")
        self.assertNotContains(page, "Семейное уведомление</strong>")
        self.assertEqual(page.context["last_sent"], AT)
        self.assertEqual(len(page.context["history"]), 10)
        self.assertContains(page, "history=2#history")
        second = self.client.get(self.url, {"history": 2})
        self.assertEqual(len(second.context["history"]), 1)
        self.assertEqual(second.context["history"][0]["due_at"], due)
        self.client.force_login(self.family)
        page = self.client.get(self.url, {"account": owner.pk, "history": 2})
        self.assertEqual(page.context["history"].paginator.count, 2)
        self.assertContains(page, "Повторное семейное уведомление")
        self.assertContains(page, "Семейное уведомление</strong>")
        self.assertNotContains(page, "Сводка · Прошлая неделя")
        self.access.delete()
        page = self.client.get(self.url)
        self.assertNotContains(page, "Луна")
        self.assertIsNone(page.context["last_sent"])
        self.assertFalse(page.context["history"])

    def test_revocation_during_digest_render_prevents_send(self):
        family = self.connect(family=True)
        family.morning_time = time(0, 5)
        family.save()
        original = digests.content

        def revoke(job, now):
            payload = original(job, now)
            self.access.delete()
            return payload

        with patch.object(digests, "content", side_effect=revoke):
            digests.dispatch(AT, 1)
        self.api.assert_not_called()
        self.assertIsNone(Digest.objects.get().sent_at)
