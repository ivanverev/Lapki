from datetime import time, timedelta
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from pets.models import Pet

from . import accounts
from .forms import ACCOUNT_CHANGED, INVALID_ACTION, INVALID_FIELDS
from .models import Pairing, TelegramAccount
from .tests import AT, ReminderTestCase


class SubscriptionWriteTests(ReminderTestCase):
    def test_inaccessible_selection_keeps_previous_subscriptions(self):
        account = self.connect()
        original = account.subscriptions.get()
        new = Pet.objects.create(owner=self.owner, name="Марта", species="cat")
        self.assertFalse(accounts.set_subscriptions(account, [new.pk, self.other_pet.pk]))
        self.assertEqual(account.subscriptions.get(), original)
        self.assertTrue(accounts.set_subscriptions(account, []))
        self.assertFalse(account.subscriptions.exists())

    def test_revoked_access_rolls_back_confirmation_and_keeps_link(self):
        token = accounts.start_pairing(self.family)
        code = accounts.claim(token, 2002, "")
        self.access.delete()
        error = accounts.confirm(self.family, token, code, [self.pet.pk])
        self.assertEqual(error, accounts.PETS_CHANGED)
        self.assertFalse(TelegramAccount.objects.exists())
        self.assertEqual(Pairing.objects.get().attempts, 0)
        self.assertIsNone(accounts.confirm(self.family, token, code, []))
        self.assertFalse(TelegramAccount.objects.get().subscriptions.exists())


class SettingsFormTests(ReminderTestCase):
    def begin(self):
        self.client.post(self.url, {"action": "connect"})
        return self.client.session["telegram_start"]

    def test_only_well_formed_codes_count_and_input_is_not_echoed(self):
        token = self.begin()
        with patch("reminders.accounts.secrets.randbelow", return_value=42):
            code = accounts.claim(token, 2002, "")
        data = {"action": "confirm", "pet": self.pet.pk}
        with self.assertNoLogs("reminders"):
            for value in ("", "12345", "1234567", "１２３４５６", "secret", [code, code]):
                page = self.client.post(self.url, {**data, "code": value}, follow=True)
                self.assertNotContains(page, f'value="{code}"')
                self.assertNotContains(page, token)
                self.assertEqual(Pairing.objects.get().attempts, 0)
            wrong = self.client.post(self.url, {**data, "code": "987654"}, follow=True)
        self.assertContains(wrong, "Код не подошёл")
        self.assertContains(wrong, f'value="{self.pet.pk}" checked')
        self.assertNotContains(wrong, "987654")
        self.assertNotIn("987654", str(dict(self.client.session)))
        self.assertEqual(Pairing.objects.get().attempts, 1)
        self.assertFalse(TelegramAccount.objects.exists())
        self.client.post(self.url, {"action": "confirm", "code": code})
        self.assertFalse(TelegramAccount.objects.get().subscriptions.exists())
        self.assertNotIn("telegram_start", self.client.session)
        self.assertNotIn("telegram_selected_pets", self.client.session)

    def test_expired_and_replaced_links_cannot_confirm_or_cancel_a_new_link(self):
        token = self.begin()
        code = accounts.claim(token, 2002, "")
        self.clock.return_value += accounts.PAIRING_TTL
        data = {"action": "confirm", "code": code}
        self.assertContains(self.client.post(self.url, data, follow=True), accounts.EXPIRED)
        new = accounts.start_pairing(self.owner)
        self.assertContains(self.client.post(self.url, data, follow=True), accounts.EXPIRED)
        self.client.post(self.url, {"action": "cancel"})
        self.assertEqual(Pairing.objects.get().token_hash, accounts.digest(new))
        self.assertFalse(TelegramAccount.objects.exists())

    def test_confirmation_rejects_foreign_or_repeated_pets_before_consuming_code(self):
        token = self.begin()
        code = accounts.claim(token, 2002, "")
        for extra in (self.other_pet.pk, self.pet.pk):
            data = {"action": "confirm", "code": code, "pet": [self.pet.pk, extra]}
            page = self.client.post(self.url, data)
            self.assertTrue(page.context["subscription_form"].has_error("pet"))
            self.assertContains(page, f'value="{self.pet.pk}" checked')
            self.assertNotContains(page, f'value="{code}"')
            self.assertNotContains(page, self.other_pet.name)
            self.assertFalse(TelegramAccount.objects.exists())
            self.assertEqual(Pairing.objects.get().attempts, 0)

    def test_missing_or_foreign_account_never_changes_settings(self):
        account = self.connect()
        other = self.connect(family=True)
        for action in ("save", "pause", "resume", "test", "disconnect", "repeat", "digests"):
            for fields, error in (
                ({}, ACCOUNT_CHANGED),
                ({"account_id": other.pk}, ACCOUNT_CHANGED),
                ({"account_id": [other.pk, account.pk]}, INVALID_FIELDS),
            ):
                with self.subTest(action=action, fields=fields):
                    page = self.client.post(self.url, {"action": action, **fields}, follow=True)
                    self.assertContains(page, error)
        for current in (account, other):
            current.refresh_from_db()
            self.assertIsNotNone(current.enabled_since)
            self.assertEqual(current.subscriptions.get().pet, self.pet)
            self.assertIsNone(current.last_test_at)
        self.api.assert_not_called()

    def test_unknown_mixed_and_repeated_parameters_do_not_run_any_action(self):
        account = self.connect()
        for payload in (
            {},
            {"action": "unknown"},
            {"action": ["pause", "disconnect"]},
            {"action": "test", "chat_id": 3003},
            {"action": "save", "code": "123456"},
            {"action": "save", "pet": SimpleUploadedFile("pet", b"1")},
            {"action": "repeat", "repeat_minutes": [15, 25]},
            {"action": "repeat", "repeat_minutes": 15, "auto_repeat": "bogus"},
            {"action": "repeat", "repeat_minutes": 15, "auto_repeat": ["on", "on"]},
            {"action": "digests", "weekly_time": ["10:00", "12:00"]},
        ):
            data = {"account_id": account.pk, **payload}
            page = self.client.post(self.url, data, follow=True)
            error = INVALID_ACTION if payload.get("action") in (None, "unknown") else INVALID_FIELDS
            self.assertContains(page, error)
        account.refresh_from_db()
        self.assertEqual(account.repeat_minutes, 10)
        self.assertIsNone(account.weekly_time)
        self.assertIsNotNone(account.enabled_since)
        self.assertEqual(account.subscriptions.get().pet, self.pet)
        self.api.assert_not_called()

    def test_save_redisplays_only_safe_choices_and_preserves_saved_subscriptions(self):
        account = self.connect()
        new = Pet.objects.create(owner=self.owner, name="Марта", species="cat")
        data = {"action": "save", "account_id": account.pk}
        for bad in (self.other_pet.pk, new.pk, "0", "bogus", "9" * 50):
            page = self.client.post(self.url, {**data, "pet": [new.pk, bad]})
            self.assertTrue(page.context["subscription_form"].has_error("pet"))
            self.assertContains(page, f'value="{new.pk}" checked')
            self.assertNotContains(page, f'value="{self.pet.pk}" checked')
            self.assertNotContains(page, self.other_pet.name)
            self.assertEqual(account.subscriptions.get().pet, self.pet)
        self.client.post(self.url, {**data, "pet": [self.pet.pk, new.pk]})
        self.assertEqual(account.subscriptions.count(), 2)

    def test_revocation_after_display_or_after_validation_preserves_other_subscriptions(self):
        self.client.force_login(self.family)
        account = self.connect(family=True)
        own = Pet.objects.create(owner=self.family, name="Юла", species="dog")
        accounts.set_subscriptions(account, [own.pk])
        self.assertContains(self.client.get(self.url), "Луна")
        save = accounts.set_subscriptions

        def revoke(current, selected):
            self.access.delete()
            return save(current, selected)

        data = {"action": "save", "account_id": account.pk, "pet": self.pet.pk}
        with patch.object(accounts, "set_subscriptions", side_effect=revoke) as write:
            page = self.client.post(self.url, data)
            write.assert_called_once()
            self.assertContains(page, accounts.PETS_CHANGED)
            self.assertEqual(account.subscriptions.get().pet, own)
            self.assertContains(self.client.post(self.url, data), accounts.PETS_CHANGED)
            write.assert_called_once()
        self.assertEqual(account.subscriptions.get().pet, own)

    def test_csrf_and_test_message_cooldown(self):
        account = self.connect()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        data = {"action": "test", "account_id": account.pk}
        self.assertEqual(client.post(self.url, data).status_code, 403)
        self.api.assert_not_called()
        client.get(self.url)
        data["csrfmiddlewaretoken"] = client.cookies["csrftoken"].value
        client.post(self.url, data)
        self.clock.return_value = AT + timedelta(seconds=59)
        self.assertContains(client.post(self.url, data, follow=True), "через минуту")
        self.assertEqual(len(self.received()), 1)
        self.clock.return_value = AT + timedelta(minutes=1)
        client.post(self.url, data)
        self.assertEqual(len(self.received()), 2)

    def test_invalid_digest_preserves_times_and_valid_input(self):
        account = self.connect()
        account.morning_time = time(7)
        account.save()
        data = {
            "action": "digests",
            "account_id": account.pk,
            "morning_time": "08:00",
            "evening_time": "20:00:34",
            "weekly_time": "",
            "ending_time": "",
        }
        page = self.client.post(self.url, data)
        self.assertContains(page, "Укажите время в часах и минутах")
        self.assertContains(page, 'value="08:00"')
        data.pop("evening_time")
        self.assertContains(self.client.post(self.url, data, follow=True), INVALID_FIELDS)
        account.refresh_from_db()
        self.assertEqual(account.morning_time, time(7))
