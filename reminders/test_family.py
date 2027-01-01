from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse

from pets.models import PetAccess
from treatment.services import schedule

from . import accounts, bot, delivery, messages, telegram
from .forms import INVALID_ACTION, INVALID_FIELDS, FamilyForm
from .models import FamilyCancellation, FamilyRule, Reminder, TelegramAccount
from .tests import AT, ReminderTestCase, incoming


class FamilyChannelTests(ReminderTestCase):
    def setUp(self):
        super().setUp()
        self.clock.return_value = AT - timedelta(minutes=5)
        self.primary = self.connect()
        self.backup = self.connect(family=True)
        self.backup.username = "private_telegram_handle"
        self.backup.chat_id = 987654321
        self.backup.save()
        self.settings_url = reverse("family_settings", args=[self.pet.pk])
        self.roles = {
            "rule_version": self.client.get(self.settings_url).context["rule_version"],
            "responsible": self.primary.subscriptions.get().pk,
            "backup": self.backup.subscriptions.get().pk,
            "delay_minutes": 30,
        }

    def test_stale_forms_do_not_replace_or_disable(self):
        old = self.roles.copy()
        rule = self.enable()
        self.assertEqual(self.client.post(self.settings_url, old).status_code, 409)
        stale = self.roles.copy()
        self.roles["delay_minutes"] = 15
        new = self.enable()
        self.assertNotEqual(rule.pk, new.pk)
        delivery.enqueue(AT)
        ids = list(Reminder.objects.values_list("pk", flat=True))
        for data in (stale, {"action": "disable", "rule_version": stale["rule_version"]}):
            self.assertContains(
                self.client.post(self.settings_url, data), "уже изменились", status_code=409
            )
            self.assertEqual(FamilyRule.objects.get(), new)
            self.assertEqual(list(Reminder.objects.values_list("pk", flat=True)), ids)

    def enable(self):
        self.roles["rule_version"] = self.client.get(self.settings_url).context["rule_version"]
        self.assertRedirects(self.client.post(self.settings_url, self.roles), self.url)
        self.roles["rule_version"] = self.client.get(self.settings_url).context["rule_version"]
        return FamilyRule.objects.get()

    def test_only_explicit_disable_can_remove_the_current_rule(self):
        original = self.enable()
        changed = {**self.roles, "delay_minutes": 5}
        for data, error in (
            ({**changed, "action": "unknown"}, INVALID_ACTION),
            ({**changed, "action": ""}, INVALID_ACTION),
            ({**changed, "action": "disable"}, INVALID_FIELDS),
            ({**changed, "delay_minutes": [30, 5]}, INVALID_FIELDS),
            ({"action": ["disable", "disable"]}, INVALID_FIELDS),
        ):
            page = self.client.post(self.settings_url, data, follow=True)
            self.assertContains(page, error)
            current = FamilyRule.objects.get()
            self.assertEqual(current, original)
            self.assertEqual(current.delay_minutes, 30)
        self.assertRedirects(
            self.client.post(
                self.settings_url, {"action": "disable", "rule_version": self.roles["rule_version"]}
            ),
            self.url,
        )
        self.assertFalse(FamilyRule.objects.exists())

    def dispatch_at(self, minutes, expected):
        self.clock.return_value = AT + timedelta(minutes=minutes)
        delivery.dispatch()
        self.assertEqual([msg["chat_id"] for msg in self.received()], expected)

    def third_subscriber(self):
        PetAccess.objects.create(user=self.other, pet=self.pet)
        account = TelegramAccount.objects.create(
            user=self.other, chat_id=3003, enabled_since=self.clock.return_value
        )
        accounts.set_subscriptions(account, [self.pet.pk])
        account.subscriptions.update(started_at=self.clock.return_value)
        return account.subscriptions.get()

    def test_blocked_chat_is_absent_from_both_lists_even_with_enabled_since(self):
        self.third_subscriber()
        self.backup.blocked = True
        self.backup.save()
        page = self.client.get(self.settings_url)
        self.assertContains(page, "чат заблокирован")
        self.assertContains(page, "· Можно назначить", count=2)
        self.assertNotContains(page, self.backup.username)
        self.assertNotContains(page, str(self.backup.chat_id))
        self.assertNotContains(page, f'<option value="{self.roles["backup"]}"')
        for field in ("backup", "responsible"):
            data = {**self.roles, field: self.roles["backup"]}
            if field == "responsible":
                data["backup"] = self.roles["responsible"]
            response = self.client.post(self.settings_url, data)
            self.assertTrue(response.context["form"].has_error(field))
        self.assertFalse(FamilyRule.objects.exists())

    def test_recheck_both_roles_after_validation_preserves_existing_rule(self):
        original = self.enable()
        is_valid = FamilyForm.is_valid
        for account in (self.primary, self.backup):
            with self.subTest(account=account.pk):

                def pause_after_validation(form, target=account):
                    valid = is_valid(form)
                    accounts.set_enabled(target, False)
                    return valid

                with patch.object(FamilyForm, "is_valid", autospec=True) as validate:
                    validate.side_effect = pause_after_validation
                    data = {**self.roles, "delay_minutes": 5}
                    response = self.client.post(self.settings_url, data)
                self.assertContains(response, "Доступность участников изменилась")
                self.assertEqual(FamilyRule.objects.get().pk, original.pk)
                accounts.set_enabled(account, True)

    def test_unsubscribed_inactive_and_mismatched_access_are_unavailable(self):
        accounts.set_subscriptions(self.backup, [])
        self.assertContains(self.client.get(self.settings_url), "Нет подписки на питомца")
        accounts.set_subscriptions(self.backup, [self.pet.pk])
        self.roles["backup"] = self.backup.subscriptions.get().pk
        self.family.is_active = False
        self.family.save()
        self.assertContains(self.client.post(self.settings_url, self.roles), "неактивна")
        self.family.is_active = True
        self.family.save()
        self.backup.subscriptions.update(access=None)
        self.assertContains(self.client.post(self.settings_url, self.roles), "Нет доступа")
        self.assertFalse(FamilyRule.objects.exists())

    def test_pause_resume_skips_current_backup_but_next_intake_keeps_delay(self):
        rule = self.enable()
        self.dispatch_at(0, [1001])
        self.clock.return_value += timedelta(minutes=1)
        accounts.set_enabled(self.backup, False)
        for url in (self.url, self.settings_url):
            self.assertContains(self.client.get(url), "Резервное уведомление недоступно")
        self.assertContains(self.client.post(self.settings_url, self.roles), "на паузе")
        self.assertEqual(FamilyRule.objects.get().pk, rule.pk)
        accounts.set_enabled(self.backup, True)
        self.dispatch_at(30, [1001])
        self.dispatch_at(480, [1001, 1001])
        self.dispatch_at(510, [1001, 1001, self.backup.chat_id])

    def test_403_on_primary_does_not_cancel_backup(self):
        self.enable()
        self.api.side_effect = [telegram.TelegramError(403), {"message_id": 21}]
        with self.assertLogs("reminders.delivery", level="WARNING"):
            self.dispatch_at(0, [1001])
        self.assertContains(self.client.get(self.url), "Первое напоминание недоступно")
        self.assertEqual(Reminder.objects.get(subscription__account=self.primary).state, "failed")
        self.dispatch_at(29, [1001])
        self.dispatch_at(30, [1001, self.backup.chat_id])

    def test_403_on_backup_requires_recovery_before_reassignment(self):
        self.enable()
        self.dispatch_at(0, [1001])
        self.api.side_effect = telegram.TelegramError(403)
        with self.assertLogs("reminders.delivery", level="WARNING"):
            self.dispatch_at(30, [1001, self.backup.chat_id])
        self.api.side_effect = None
        self.client.force_login(self.family)
        for action in ("pause", "resume"):
            self.client.post(self.url, {"action": action, "account_id": self.backup.pk})
        self.backup.refresh_from_db()
        self.assertTrue(self.backup.blocked)
        self.assertIsNone(self.backup.enabled_since)
        self.client.force_login(self.owner)
        for url in (self.url, self.settings_url):
            page = self.client.get(url)
            self.assertContains(page, "чат заблокирован")
            self.assertNotContains(page, self.backup.username)
            self.assertNotContains(page, str(self.backup.chat_id))
        self.assertContains(self.client.post(self.settings_url, self.roles), "Участник недоступен")
        bot.handle_update(incoming("/resume", chat=self.backup.chat_id))
        self.assertNotContains(self.client.get(self.url), "чат заблокирован")
        self.enable()
        self.api.reset_mock()
        self.dispatch_at(480, [1001])
        self.dispatch_at(510, [1001, self.backup.chat_id])

    def test_site_test_restores_connection_but_does_not_resume_automatically(self):
        accounts.set_enabled(self.backup, False, blocked=True)
        self.client.force_login(self.family)
        self.client.post(self.url, {"action": "test", "account_id": self.backup.pk})
        self.backup.refresh_from_db()
        self.assertFalse(self.backup.blocked)
        self.assertIsNone(self.backup.enabled_since)
        self.client.post(self.url, {"action": "resume", "account_id": self.backup.pk})
        self.client.force_login(self.owner)
        self.enable()

    def test_block_between_claim_and_send_is_rechecked(self):
        self.enable()
        self.dispatch_at(0, [1001])
        render = messages.card

        def block(item):
            accounts.set_enabled(self.backup, False, blocked=True)
            return render(item)

        with patch.object(messages, "card", side_effect=block):
            self.dispatch_at(30, [1001])
        self.assertEqual(Reminder.objects.get(subscription__account=self.backup).state, "finished")

    def test_backup_blocked_before_retry_is_skipped(self):
        self.enable()
        self.dispatch_at(0, [1001])
        self.api.side_effect = telegram.TelegramError(429, 60)
        with self.assertLogs("reminders.delivery", level="WARNING"):
            self.dispatch_at(30, [1001, self.backup.chat_id])
        self.api.side_effect = None
        accounts.set_enabled(self.backup, False, blocked=True)
        self.dispatch_at(31, [1001, self.backup.chat_id])
        self.assertContains(self.client.get(self.url), "Резервное уведомление недоступно")

    def test_inactive_primary_invalidates_the_pending_alert(self):
        self.roles.update(responsible=self.roles["backup"], backup=self.roles["responsible"])
        self.enable()
        self.dispatch_at(0, [self.backup.chat_id])
        self.family.is_active = False
        self.family.save()
        page = self.client.get(self.url)
        self.assertContains(page, "Учётная запись неактивна")
        self.assertContains(page, "Резервное уведомление недоступно")
        self.dispatch_at(30, [self.backup.chat_id])

    def test_unsubscribe_cancels_pending_job_and_explains_why_to_owner_only(self):
        self.enable()
        self.dispatch_at(0, [1001])
        accounts.set_subscriptions(self.primary, [])
        self.assertFalse(FamilyRule.objects.exists())
        self.dispatch_at(30, [1001])
        for url in (self.url, self.settings_url):
            self.assertContains(self.client.get(url), "отписался от питомца")
        self.client.force_login(self.family)
        self.assertNotContains(self.client.get(self.url), "отписался от питомца")
        self.client.force_login(self.owner)
        accounts.set_subscriptions(self.primary, [self.pet.pk])
        self.roles["responsible"] = self.primary.subscriptions.get().pk
        self.enable()
        self.assertFalse(FamilyCancellation.objects.exists())

    def test_revocation_removes_rule_and_does_not_keep_member_identity(self):
        self.enable()
        self.dispatch_at(0, [1001])
        self.access.delete()
        self.dispatch_at(30, [1001])
        page = self.client.get(self.settings_url)
        self.assertContains(page, "Отозван семейный доступ")
        self.assertNotContains(page, self.backup.username)
        self.assertNotContains(page, ">family<")
        self.assertContains(self.client.get(self.url), "Отозван семейный доступ")

    def test_replacing_primary_and_backup_prevents_old_delivery(self):
        self.enable()
        self.dispatch_at(0, [1001])
        self.clock.return_value += timedelta(minutes=1)
        new_primary = self.third_subscriber()
        self.roles.update(responsible=new_primary.pk, backup=self.roles["responsible"])
        self.enable()
        self.assertEqual(self.backup.subscriptions.get().skip_through, self.clock.return_value)
        self.dispatch_at(30, [1001])
        accounts.set_subscriptions(self.backup, [])
        self.dispatch_at(480, [1001, 3003])
        self.dispatch_at(510, [1001, 3003, 1001])

    def test_replacement_cancels_automatic_repeat_for_previous_backup(self):
        accounts.set_repeat(self.backup, 10, True)
        self.enable()
        self.dispatch_at(0, [1001])
        self.dispatch_at(30, [1001, self.backup.chat_id])
        self.roles.update(responsible=self.roles["backup"], backup=self.roles["responsible"])
        self.enable()
        self.dispatch_at(40, [1001, self.backup.chat_id])
        self.assertEqual(Reminder.objects.get(repeat=True).state, "finished")

    def test_mark_before_deadline_cancels_delayed_alert(self):
        self.enable()
        self.dispatch_at(0, [1001])
        self.clock.return_value += timedelta(minutes=29, seconds=59)
        schedule.mark(self.row.pk, self.family, "taken", self.clock.return_value)
        self.dispatch_at(30, [1001])
