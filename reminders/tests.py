import json
import re
from datetime import date, time, timedelta
from html import escape, unescape
from io import BytesIO, StringIO
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from uuid import uuid4

from django.apps import apps
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from medications.models import Medication
from pets.models import Pet, PetAccess
from treatment.models import Course, Intake, Prescription, PrescriptionSlot
from treatment.services import schedule

from . import accounts, bot, delivery, digests, messages, telegram
from .models import (
    BotUpdate,
    Digest,
    DispatchStatus,
    FamilyRule,
    Pairing,
    Reminder,
    Subscription,
    TelegramAccount,
)

DAY = date(2026, 12, 21)
AT = schedule.midnight(DAY) + timedelta(minutes=5)
SETTINGS = {
    "TELEGRAM_BOT_TOKEN": "dummy-token",
    "TELEGRAM_BOT_USERNAME": "LapkiTestBot",
    "LAPKI_SITE_URL": "https://example.org",
    "TELEGRAM_WEBHOOK_SECRET": "w" * 36,
    "TELEGRAM_DISPATCH_SECRET": "d" * 36,
    "PASSWORD_HASHERS": ["django.contrib.auth.hashers.MD5PasswordHasher"],
}


def incoming(text, chat=1001, number=1, kind="private"):
    return {
        "update_id": number,
        "message": {
            "from": {"id": chat, "username": "lapki_user"},
            "chat": {"type": kind, "id": chat},
            "text": text,
        },
    }


def callback(item, action, number=1, chat=None):
    chat = chat or item.subscription.account.chat_id
    return press(f"{item.pk}:{action}", number, chat, item.message_id)


def button_data(message, label):
    rows = message["reply_markup"]["inline_keyboard"]
    return next(key["callback_data"] for row in rows for key in row if label in key["text"])


def press(data, number, chat=1001, message_id=88):
    return {
        "update_id": number,
        "callback_query": {
            "id": str(number),
            "data": data,
            "from": {"id": chat},
            "message": {"chat": {"id": chat, "type": "private"}, "message_id": message_id},
        },
    }


class ReminderFixtures:
    @classmethod
    def setUpTestData(cls):
        cls.owner, cls.family, cls.other = [
            get_user_model().objects.create_user(name) for name in ("owner", "family", "other")
        ]
        cls.pet = Pet.objects.create(owner=cls.owner, name="Луна & Марс", species="cat")
        with patch("django.utils.timezone.now", return_value=AT - timedelta(hours=2)):
            cls.access = PetAccess.objects.create(user=cls.family, pet=cls.pet)
        cls.other_pet = Pet.objects.create(owner=cls.other, name="Друг", species="dog")
        cls.course = Course.objects.create(
            pet=cls.pet, title="Проверка", start_date=DAY, end_date=DAY
        )
        cls.rx = Prescription.objects.create(
            course=cls.course,
            start_date=DAY,
            end_date=DAY,
            medicine_name="Тест <А>",
            dose_text="1 порция",
            directions="Только по назначению <врача>.",
        )
        for hour in (0, 8):
            PrescriptionSlot.objects.create(
                prescription=cls.rx, weekday=DAY.weekday(), local_time=time(hour, 5)
            )
        with patch("django.utils.timezone.now", return_value=AT - timedelta(hours=2)):
            schedule.publish(
                cls.rx.pk, user=cls.owner, expected_version=schedule.preview_version(cls.rx)
            )
        cls.rx.refresh_from_db()
        cls.row = cls.rx.intakes.first()

    def setUp(self):
        clock = patch("django.utils.timezone.now", return_value=AT)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        api = patch("reminders.telegram.call", return_value={"message_id": 88})
        self.api = api.start()
        self.addCleanup(api.stop)
        self.client.force_login(self.owner)
        self.url = reverse("reminders")

    def connect(self, family=False):
        before = AT - timedelta(hours=1)
        account = TelegramAccount.objects.create(
            user=self.family if family else self.owner,
            chat_id=2002 if family else 1001,
            enabled_since=before,
        )
        accounts.set_subscriptions(account, [self.pet.pk])
        account.subscriptions.update(started_at=before)
        return account

    def send(self):
        self.connect()
        delivery.dispatch()
        return Reminder.objects.get()

    def received(self, method="sendMessage"):
        return [call.kwargs for call in self.api.call_args_list if call.args[0] == method]


@override_settings(**SETTINGS)
class ReminderTestCase(ReminderFixtures, TestCase):
    pass


class LinkTests(ReminderTestCase):
    def test_badge_works_without_telegram_and_respects_access(self):
        page = self.client.get(self.url)
        self.assertContains(page, "Сегодня без отметки · 1")
        self.assertContains(page, "Луна &amp; Марс")
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(self.url), "Сегодня без отметки")
        self.client.force_login(self.family)
        self.assertContains(self.client.get(self.url), "Сегодня без отметки · 1")
        schedule.mark(self.row.pk, self.owner, "taken", AT)
        self.assertNotContains(self.client.get(self.url), "Сегодня без отметки")

    def begin(self):
        page = self.client.post(self.url, {"action": "connect"}, follow=True)
        self.assertContains(page, "Подтвердить подключение")
        self.assertNotContains(page, "dummy-token")
        self.assertNotContains(page, "Друг")
        self.assertIn("no-store", page.headers["Cache-Control"])
        return re.search(r"https://t.me/LapkiTestBot\?start=([\w-]+)", page.content.decode())[1]

    def test_retry_pairing_from_same_chat_after_failure(self):
        token = self.begin()
        update = incoming(f"/start {token}")
        self.api.side_effect = telegram.TelegramError(503)
        with self.assertLogs("reminders.bot", level="WARNING"):
            bot.handle_update(update)
        pair = Pairing.objects.get()
        code = re.search(r"<code>([0-9]{6})</code>", self.received()[0]["text"])[1]
        bot.handle_update(update)
        self.assertEqual(len(self.received()), 1)
        self.assertIsNone(accounts.claim(token, 2002, ""))
        self.api.side_effect = None
        bot.handle_update(incoming(f"/start {token}", number=2))
        new = re.search(r"<code>([0-9]{6})</code>", self.received()[-1]["text"])[1]
        self.assertNotEqual(new, code)
        self.assertTrue(accounts.confirm(self.owner, token, code, []))
        self.assertEqual(pair.expires_at, Pairing.objects.get().expires_at)
        self.assertIsNone(accounts.confirm(self.owner, token, new, [self.pet.pk]))

    def test_rebind_subscriptions_after_ownership_changes(self):
        account = self.connect()
        delivery.enqueue(AT)
        original = account.subscriptions.get()
        self.pet.owner = self.other
        self.pet.save()
        self.assertFalse(accounts.set_subscriptions(account, [self.pet.pk]))
        grant = self.pet.access.create(user=self.owner)
        self.assertTrue(accounts.set_subscriptions(account, [self.pet.pk]))
        sub = account.subscriptions.get()
        self.assertNotEqual(sub.pk, original.pk)
        self.assertEqual(sub.access_id, grant.pk)
        self.assertFalse(Reminder.objects.exists())
        self.pet.owner = self.owner
        self.pet.save()
        self.assertTrue(accounts.set_subscriptions(account, [self.pet.pk]))
        grant.delete()
        self.assertIsNone(account.subscriptions.get().access_id)

    def test_pairing_requires_private_start_and_code_in_same_site_account(self):
        token = self.begin()
        self.assertNotEqual(token, Pairing.objects.get().token_hash)
        bot.handle_update(incoming(f"/start {token}", kind="group"))
        self.api.assert_not_called()
        bot.handle_update(incoming(f"/start {token}", number=2))
        code = re.search(r"<code>([0-9]{6})</code>", self.received()[0]["text"])[1]
        check = button_data(self.received()[0], "Проверить подключение")
        bot.handle_update(press(check, 3))
        self.assertIn("на сайте", self.received("answerCallbackQuery")[-1]["text"])
        self.assertFalse(self.received("editMessageText"))
        self.assertFalse(TelegramAccount.objects.exists())
        self.assertIsNone(accounts.claim(token, 3003, ""))
        self.assertTrue(accounts.confirm(self.other, token, code, []))
        data = {"action": "confirm", "code": code, "pet": [self.pet.pk]}
        page = self.client.post(self.url, data, follow=True)
        self.assertContains(page, "@lapki_user")
        self.assertContains(page, "08:05")
        self.assertNotContains(page, token)
        self.assertFalse(Pairing.objects.exists())
        account = TelegramAccount.objects.get(user=self.owner)
        self.assertEqual(account.chat_id, 1001)
        self.assertEqual(account.subscriptions.get().pet, self.pet)
        bot.handle_update(press(check, 4))
        menu = self.received("editMessageText")[-1]
        self.assertIn("Главное меню", menu["text"])
        self.assertNotIn("<code>", menu["text"])
        self.assertIsNone(accounts.claim(accounts.start_pairing(self.other), 1001, ""))
        self.client.post(self.url, {"action": "disconnect", "account_id": account.pk})
        self.assertFalse(TelegramAccount.objects.exists())
        self.assertTrue(self.rx.intakes.exists())

    def test_expired_rotated_and_cancelled_links(self):
        token, rotated = self.begin(), self.begin()
        self.assertIsNone(accounts.claim(token, 1001, ""))
        self.clock.return_value += timedelta(minutes=10)
        self.assertIsNone(accounts.claim(rotated, 1001, ""))
        current = self.begin()
        self.client.post(self.url, {"action": "cancel"})
        self.assertIsNone(accounts.claim(current, 1001, ""))

    def test_pin_attempt_limit_and_expiry(self):
        token = self.begin()
        code = accounts.claim(token, 1001, "")
        for _ in range(5):
            self.assertTrue(accounts.confirm(self.owner, token, "wrong", []))
        self.assertFalse(Pairing.objects.exists())
        self.assertTrue(accounts.confirm(self.owner, token, code, []))
        token = self.begin()
        code = accounts.claim(token, 1001, "")
        self.clock.return_value += timedelta(minutes=11)
        self.assertTrue(accounts.confirm(self.owner, token, code, []))

    def test_login_csrf_and_pet_scope(self):
        self.assertRedirects(Client().get(self.url), "/login/?next=/reminders/")
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.owner)
        self.assertEqual(protected.post(self.url, {"action": "connect"}).status_code, 403)
        account = self.connect()
        self.client.post(
            self.url, {"action": "save", "account_id": account.pk, "pet": [self.other_pet.pk]}
        )
        self.assertEqual(account.subscriptions.get().pet, self.pet)
        self.client.post(self.url, {"action": "save", "account_id": account.pk})
        self.assertFalse(account.subscriptions.exists())

    def test_disconnect_during_save_does_not_restore_subscriptions(self):
        account = self.connect()
        save = accounts.set_subscriptions

        def disconnected(current, selected):
            TelegramAccount.objects.filter(pk=current.pk).delete()
            return save(current, selected)

        data = {"action": "save", "account_id": account.pk, "pet": [self.pet.pk]}
        with patch.object(accounts, "set_subscriptions", side_effect=disconnected):
            page = self.client.post(self.url, data, follow=True)
        self.assertContains(page, "Подключение Telegram изменилось")
        self.assertFalse(Subscription.objects.exists())
        self.assertFalse(TelegramAccount.objects.exists())

    def test_old_settings_page_cannot_change_a_reconnected_chat(self):
        account = self.connect()
        page = self.client.get(self.url)
        self.assertContains(page, f'name="account_id" value="{account.pk}"', count=5)
        previous = account.pk
        account.delete()
        current = self.connect()
        for action in ("save", "pause", "test", "disconnect", "repeat", "digests"):
            with self.subTest(action=action):
                page = self.client.post(
                    self.url, {"action": action, "account_id": previous}, follow=True
                )
                self.assertContains(page, "Подключение Telegram изменилось")
                current.refresh_from_db()
                self.assertIsNotNone(current.enabled_since)
                self.assertEqual(current.subscriptions.get().pet, self.pet)
        self.api.assert_not_called()

    @override_settings(TELEGRAM_BOT_TOKEN="")
    def test_site_without_credentials(self):
        response = self.client.post(self.url, {"action": "connect"}, follow=True)
        self.assertContains(response, "бот пока не настроен")
        self.assertFalse(Pairing.objects.exists())
        self.assertNotContains(response, "https://t.me/")
        self.api.assert_not_called()

    def test_test_message_has_cooldown_and_no_intake_data(self):
        account = self.connect()
        for _ in range(2):
            self.client.post(self.url, {"action": "test", "account_id": account.pk})
        self.assertEqual(len(self.received()), 1)
        self.assertNotIn("Луна", self.received()[0]["text"])
        self.assertEqual(button_data(self.received()[0], "Главное меню"), "nav:menu")
        self.assertFalse(Reminder.objects.exists())

    def test_wrong_code_preserves_opt_out(self):
        token = self.begin()
        accounts.claim(token, 1001, "")
        page = self.client.post(self.url, {"action": "confirm", "code": "invalid"}, follow=True)
        self.assertContains(page, "Код не подошёл")
        self.assertNotContains(page, "checked")

    def test_site_warns_if_scheduler_offline_even_after_successful_test(self):
        account = self.connect()
        delivery.dispatch()
        self.assertNotContains(self.client.get(self.url), "не завершил полный проход")
        self.clock.return_value += timedelta(minutes=4)
        self.client.post(self.url, {"action": "test", "account_id": account.pk})
        self.assertContains(self.client.get(self.url), "не завершил полный проход")
        delivery.dispatch()
        self.assertNotContains(self.client.get(self.url), "не завершил полный проход")


class ReminderAdminTests(ReminderTestCase):
    def test_project_models_have_lists_and_search(self):
        for app in ("pets", "treatment", "medications", "reminders"):
            for model in apps.get_app_config(app).get_models():
                with self.subTest(model=model):
                    model_admin = admin.site.get_model_admin(model)
                    self.assertTrue(model_admin.list_display)
                    self.assertTrue(model_admin.search_fields)

    def test_digest_and_rule_require_view_and_are_read_only_even_for_superuser(self):
        account = self.connect()
        rule = FamilyRule.objects.create(
            pet=self.pet,
            responsible=account.subscriptions.get(),
            backup=self.connect(family=True).subscriptions.get(),
        )
        digest = Digest.objects.create(
            account=account,
            kind="morning",
            day=DAY,
            due_at=AT,
            next_try=AT,
        )
        self.owner.is_staff = True
        self.owner.save()
        for obj in (rule, digest):
            name = obj._meta.model_name
            base = f"admin:reminders_{name}_"
            listing = reverse(base + "changelist")
            detail = reverse(base + "change", args=[obj.pk])
            self.assertEqual(self.client.get(listing).status_code, 403)
            self.assertEqual(self.client.get(detail).status_code, 403)
            self.owner.user_permissions.add(
                Permission.objects.get(
                    content_type__app_label="reminders",
                    codename="view_" + name,
                )
            )
            self.assertEqual(self.client.get(listing, {"q": "owner"}).context["cl"].result_count, 1)
            self.assertEqual(self.client.get(detail).status_code, 200)
        self.owner.is_superuser = True
        self.owner.save()
        for obj in (rule, digest):
            base = f"admin:reminders_{obj._meta.model_name}_"
            self.assertEqual(self.client.get(reverse(base + "add")).status_code, 403)
            for action in ("change", "delete"):
                url = reverse(base + action, args=[obj.pk])
                self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 403)
            obj.refresh_from_db()


class DigestTests(ReminderTestCase):
    def test_one_day_course_only_on_its_own_day(self):
        pets = accounts.active_pets(self.connect())
        self.assertFalse(digests.ending_courses(pets, DAY - timedelta(days=1)).exists())
        self.assertEqual(list(digests.ending_courses(pets, DAY)), [self.course])
        self.assertFalse(digests.ending_courses(pets, DAY + timedelta(days=1)).exists())

    def test_maximum_form_values_survive_today_and_morning_plan(self):
        name, medicine, dose = "'" * 80, "'" * 512, "'" * 100
        response = self.client.post(
            reverse("new_pet"),
            {
                "submission_id": uuid4(),
                "name": name,
                "species": "cat",
            },
        )
        self.assertEqual(response.status_code, 302)
        pet = Pet.objects.get(name=name)
        course = pet.courses.create(title="План", start_date=DAY, end_date=DAY)
        response = self.client.post(
            reverse("new_rx", args=[course.pk]),
            {
                "submission_id": uuid4(),
                "medicine_name": medicine,
                "dose_text": dose,
                "start_date": DAY,
                "end_date": DAY,
                "schedule": "daily",
                "slots-TOTAL_FORMS": 1,
                "slots-INITIAL_FORMS": 0,
                "slots-0-weekday": -1,
                "slots-0-local_time": "08:55",
            },
        )
        self.assertEqual(response.status_code, 302)
        rx = course.prescriptions.get()
        schedule.publish(rx.pk, user=self.owner, expected_version=schedule.preview_version(rx))
        account = self.connect()
        accounts.set_subscriptions(account, [pet.pk])
        account.subscriptions.update(started_at=AT)
        job = Digest(account=account, day=DAY, kind="morning", due_at=AT)
        for text, _ in (bot.today(account), digests.content(job, AT)):
            self.assertIn("08:55 · " + escape(name), text)
            self.assertIn(escape(medicine) + " · " + escape(dose), text)
            self.assertNotIn("Остальные", text)

    def test_plans_escape_html_and_only_omit_whole_rows(self):
        account = self.connect()
        self.rx.medicine_name = "<b>&" + "'" * 509
        self.rx.dose_text = "🐾" * 99 + ">"
        self.rx.save(update_fields=["medicine_name", "dose_text"])
        job = Digest(account=account, day=DAY, kind="morning", due_at=AT)
        for size in (2, 40):
            if size == 40:
                Intake.objects.bulk_create(
                    [
                        Intake(prescription=self.rx, planned_at=AT + timedelta(minutes=i))
                        for i in range(1, 39)
                    ]
                )
            for text, _ in (bot.today(account), digests.content(job, AT)):
                shown = text.count(escape(self.rx.medicine_name))
                self.assertGreaterEqual(shown, 2)
                self.assertEqual(text.count(escape(self.rx.dose_text)), shown)
                self.assertNotIn("<b>&", text)
                self.assertEqual("Остальные" in text, size == 40)
                self.assertLessEqual(len(unescape(text).encode("utf-16-le")) // 2, 4096)

    def test_stale_menu_and_two_tabs(self):
        account = self.connect()
        data = {
            "action": "digests",
            "account_id": account.pk,
            "digest_version": digests.settings_version(account),
            **{k + "_time": "" for k in digests.KINDS},
        }
        token = messages.digest_token(account, "morning")
        self.client.post(self.url, {**data, "morning_time": "07:00"})
        self.client.post(self.url, {**data, "evening_time": "21:00"})
        self.assertContains(
            self.client.post(self.url, {**data, "morning_time": "08:00"}, follow=True),
            "Настройки сводок изменились",
        )
        bot.handle_update(press(f"nav:on_morning:{account.pk}:{token}", 1))
        account.refresh_from_db()
        self.assertEqual((account.morning_time, account.evening_time), (time(7), time(21)))

    def test_no_digest_before_settings_start(self):
        account = self.connect()
        account.morning_time = time(0, 4)
        account.save()
        digests.enqueue(AT)
        self.assertFalse(Digest.objects.exists())
        account.morning_time = time(0, 6)
        account.save()
        for seconds in (900, 899, 901):
            digests.enqueue(AT + timedelta(seconds=60 + seconds))
        self.assertEqual(Digest.objects.get().due_at, AT + timedelta(minutes=1))

    def test_plans_summaries_and_once_per_day(self):
        account = self.connect()
        self.client.post(
            self.url,
            {
                "action": "digests",
                "digest_version": digests.settings_version(account),
                "account_id": account.pk,
                "morning_time": "00:06",
                "evening_time": "21:00",
                "weekly_time": "09:00",
                "ending_time": "00:07",
            },
        )
        schedule.mark(self.row.pk, self.family, "taken", AT)
        for minutes in (1, 2):
            self.clock.return_value = AT + timedelta(minutes=minutes)
            delivery.dispatch()
            delivery.dispatch()
        morning, ending = self.received()
        self.assertIn("Утренний план", morning["text"])
        self.assertIn("08:05", morning["text"])
        self.assertIn("Тест &lt;А&gt;", morning["text"])
        self.assertIn("Окончание курса", ending["text"])
        self.assertIn("Проверка", ending["text"])
        self.clock.return_value = AT.replace(hour=21, minute=0)
        delivery.dispatch()
        self.assertIn("Выполнено 1 из 2", self.received()[-1]["text"])
        self.assertIn("Без отметки 1", self.received()[-1]["text"])
        self.clock.return_value = AT.replace(hour=9, minute=0) + timedelta(days=7)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 4)
        self.assertIn("21.12 – 27.12", self.received()[-1]["text"])
        self.assertIn("50%", self.received()[-1]["text"])

    def test_statistics_use_requested_cutoff_and_report_precision(self):
        self.connect()
        schedule.mark(self.row.pk, self.family, "taken", AT)
        for minute in (1, 2):
            self.rx.intakes.create(planned_at=AT + timedelta(minutes=minute))
        rows = self.rx.intakes.all()
        self.clock.return_value = AT + timedelta(hours=9)
        lines = list(digests.statistics(rows, False, AT + timedelta(minutes=2)))
        self.assertIn("Выполнено 1 из 3 (33,3%)", lines[0])
        self.assertIn("Предстоит сегодня · 1", lines)
        self.assertIn("1 из 3 (33,3%)", lines[-1])
        self.assertIn("без отметки 2", lines[-1])

    def test_menu_toggles_and_revocation_before_delivery(self):
        account = self.connect(family=True)
        for n, action in enumerate(("digests", "on_morning", "off_morning", "on_evening"), 1):
            account.refresh_from_db()
            suffix = (
                ":" + messages.digest_token(account, action.split("_")[1]) if "_" in action else ""
            )
            bot.handle_update(press(f"nav:{action}:{account.pk}{suffix}", n, chat=2002))
        account.refresh_from_db()
        self.assertIsNone(account.morning_time)
        self.assertEqual(account.evening_time, time(21))
        self.clock.return_value = AT.replace(hour=21, minute=0)
        digests.enqueue(self.clock.return_value)
        self.access.delete()
        delivery.dispatch()
        self.assertFalse(self.received())

    def test_digest_retry_rechecks_pause_and_subscription(self):
        account = self.connect()
        account.morning_time = time(7)
        account.save()
        self.clock.return_value = AT.replace(hour=7, minute=0)
        self.api.side_effect = telegram.TelegramError(429, 60)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)
        self.clock.return_value += timedelta(minutes=1)
        accounts.set_enabled(account, False)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)

    def test_ending_tomorrow_excludes_closed_and_deleted_courses(self):
        account = self.connect()
        account.ending_time = time(7)
        account.save()
        self.course.end_date += timedelta(days=1)
        self.course.save()
        self.clock.return_value = AT.replace(hour=7, minute=0)
        delivery.dispatch()
        self.assertIn("22.12.2026", self.received()[0]["text"])
        schedule.close(self.rx.pk)
        self.assertFalse(digests.ending_courses(accounts.active_pets(account), DAY).exists())


class FamilyAlertTests(ReminderTestCase):
    def setUp(self):
        super().setUp()
        self.primary = self.connect().subscriptions.get()
        self.backup = self.connect(family=True).subscriptions.get()
        self.settings_url = reverse("family_settings", args=[self.pet.pk])
        self.fields = {
            "rule_version": self.client.get(self.settings_url).context["rule_version"],
            "responsible": self.primary.pk,
            "backup": self.backup.pk,
            "delay_minutes": 30,
        }

    def enable(self):
        self.assertRedirects(self.client.post(self.settings_url, self.fields), self.url)
        self.fields["rule_version"] = self.client.get(self.settings_url).context["rule_version"]
        delivery.dispatch()
        self.assertEqual([m["chat_id"] for m in self.received()], [1001])

    def test_backup_receives_one_actionable_alert_only_after_delay(self):
        self.enable()
        self.clock.return_value += timedelta(minutes=29)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)
        self.clock.return_value += timedelta(minutes=1)
        delivery.dispatch()
        delivery.dispatch()
        self.assertEqual([m["chat_id"] for m in self.received()], [1001, 2002])
        self.assertIn("Ответственный — owner", self.received()[-1]["text"])
        alert = Reminder.objects.get(subscription=self.backup)
        bot.handle_update(callback(alert, "taken", 1))
        bot.handle_update(callback(alert, "confirm_taken", 2))
        self.row.refresh_from_db()
        self.assertEqual(self.row.marked_by, self.family)

    def start_before_intake(self):
        self.clock.return_value = AT - timedelta(minutes=5)
        self.client.post(self.settings_url, self.fields)
        self.fields["rule_version"] = self.client.get(self.settings_url).context["rule_version"]

    def dispatch_twice_at(self, minutes):
        self.clock.return_value = AT + timedelta(minutes=minutes)
        delivery.dispatch()
        delivery.dispatch()
        return [m["chat_id"] for m in self.received()]

    def test_undo_before_first_dispatch_suppresses_primary_and_backup(self):
        self.start_before_intake()
        self.clock.return_value = AT
        schedule.mark(self.row.pk, self.family, "skipped")
        schedule.undo_mark(self.row.pk, self.owner, revision=0, reason="Ошибка")
        self.assertEqual(self.dispatch_twice_at(0), [])
        self.assertEqual(self.dispatch_twice_at(30), [])
        self.assertFalse(Reminder.objects.exists())

    def test_outage_preserves_independent_backup_window(self):
        self.start_before_intake()
        self.assertEqual(self.dispatch_twice_at(30), [2002])
        text = self.received()[0]["text"]
        self.assertIn("Нет отметки", text)
        self.assertIn("Уточните", text)
        self.assertNotIn("доставлено", text.lower())
        self.assertFalse(Reminder.objects.filter(subscription=self.primary).exists())

    def test_both_grace_periods_include_last_minute(self):
        self.start_before_intake()
        self.assertEqual(self.dispatch_twice_at(15), [1001])
        self.assertEqual(self.dispatch_twice_at(45), [1001, 2002])

    def test_outage_after_both_windows(self):
        self.start_before_intake()
        self.assertEqual(self.dispatch_twice_at(46), [])

    def test_pause_only_affects_responsible_person(self):
        self.start_before_intake()
        accounts.set_enabled(self.primary.account, False)
        self.assertEqual(self.dispatch_twice_at(0), [])
        self.assertEqual(self.dispatch_twice_at(30), [2002])

    def test_disconnecting_responsible_cancels_alert(self):
        self.enable()
        self.primary.account.delete()
        self.assertEqual(self.dispatch_twice_at(30), [1001])
        self.assertFalse(FamilyRule.objects.exists())

    def test_another_member_marks_before_alert(self):
        self.enable()
        PetAccess.objects.create(user=self.other, pet=self.pet)
        schedule.mark(self.row.pk, self.other, "taken", AT)
        self.assertEqual(self.dispatch_twice_at(30), [1001])

    def test_delay_change_before_worker_does_not_send_immediate_backup(self):
        self.start_before_intake()
        self.clock.return_value = AT + timedelta(minutes=1)
        self.client.post(self.settings_url, {**self.fields, "delay_minutes": 10})
        for minute in (1, 10, 30):
            self.assertEqual(self.dispatch_twice_at(minute), [1001])
        self.assertEqual(self.dispatch_twice_at(480), [1001, 1001])
        self.assertEqual(self.dispatch_twice_at(490), [1001, 1001, 2002])

    def test_delay_change_after_dispatch_only_applies_to_next_intake(self):
        self.enable()
        self.clock.return_value += timedelta(minutes=1)
        self.client.post(self.settings_url, {**self.fields, "delay_minutes": 10})
        for minute in (1, 10, 30):
            self.assertEqual(self.dispatch_twice_at(minute), [1001])
        self.assertEqual(self.dispatch_twice_at(490), [1001, 1001, 2002])

    def test_revoking_responsible_access_during_outage_cancels_backup(self):
        self.clock.return_value = AT - timedelta(minutes=1)
        self.client.post(
            self.settings_url,
            {
                **self.fields,
                "responsible": self.backup.pk,
                "backup": self.primary.pk,
            },
        )
        self.clock.return_value = AT + timedelta(minutes=2)
        self.access.delete()
        self.assertEqual(self.dispatch_twice_at(2), [])
        self.assertEqual(self.dispatch_twice_at(30), [])

    def test_shared_skip_prevents_alert(self):
        self.enable()
        schedule.mark(self.row.pk, self.owner, "skipped")
        self.clock.return_value += timedelta(minutes=30)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)

    def test_revocation_removes_rule_and_alert(self):
        self.enable()
        self.access.delete()
        self.clock.return_value += timedelta(minutes=30)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)
        self.assertFalse(Reminder.objects.filter(subscription=self.backup).exists())

    def test_replacing_rule_cancels_pending_alert(self):
        self.enable()
        self.client.post(self.settings_url, {**self.fields, "delay_minutes": 10})
        self.clock.return_value += timedelta(minutes=30)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)

    def test_roles_require_owner_and_two_distinct_subscribers_of_same_pet(self):
        other = TelegramAccount.objects.create(user=self.other, chat_id=3003)
        wrong = other.subscriptions.create(pet=self.other_pet)
        for backup in (self.primary.pk, wrong.pk):
            page = self.client.post(self.settings_url, {**self.fields, "backup": backup})
            self.assertTrue(page.context["form"].has_error("backup"))
        self.client.force_login(self.family)
        self.assertEqual(self.client.post(self.settings_url, self.fields).status_code, 404)


class DeliveryTests(ReminderTestCase):
    def test_repeat_uses_settings_at_acceptance(self):
        account = self.connect()

        def accept(*args, **kwargs):
            accounts.set_repeat(account, 60, True)
            return {"message_id": 88}

        self.api.side_effect = accept
        delivery.dispatch()
        repeat = Reminder.objects.get(automatic=True)
        self.assertEqual(repeat.due_at, AT + timedelta(minutes=60))
        accounts.set_repeat(account, 10, True)
        repeat.refresh_from_db()
        self.assertEqual(repeat.due_at, AT + timedelta(minutes=60))

    def test_slow_edit_requeues_latest_after_faster_worker(self):
        item = self.send()
        schedule.mark(self.row.pk, self.owner, "skipped")
        texts = []

        def delayed(chat, message, text, buttons):
            if not texts:
                texts.append("started")
                schedule.correct_mark(
                    self.row.pk,
                    self.owner,
                    revision=0,
                    status="taken",
                    actual_at=AT,
                    reason="Исправление",
                )
                delivery.deliver(item.pk)
            texts.append(text)

        with patch.object(telegram, "edit", side_effect=delayed):
            delivery.deliver(item.pk)
            self.assertIn("Пропущен", texts[-1])
            delivery.dispatch()
            self.assertIn("Выполнен", texts[-1])
        self.assertEqual(len(self.received()), 1)

    def test_idle_poll_only_reads_queue_between_maintenance_runs(self):
        self.send()
        self.clock.return_value += timedelta(seconds=10)
        with self.assertNumQueries(2):
            delivery.dispatch(maintenance=False)
        self.assertEqual(DispatchStatus.objects.get().checked_at, AT)
        self.assertEqual(len(self.received()), 1)

    def test_family_access_and_receipt_are_loaded_in_one_query(self):
        self.connect(family=True)
        delivery.dispatch()
        schedule.mark(self.row.pk, self.owner, "skipped")
        with self.assertNumQueries(1):
            item = delivery.detailed().get()
            self.assertTrue(delivery.has_access(item))
            self.assertIn("owner", messages.receipt(item.intake)[0])

    def test_family_access_must_match_both_pet_and_recipient(self):
        self.connect(family=True)
        delivery.enqueue(AT)
        for change in ({"user": self.other}, {"pet": self.other_pet, "user": self.family}):
            with self.subTest(change=change):
                PetAccess.objects.filter(pk=self.access.pk).update(**change)
                self.assertFalse(delivery.has_access(delivery.detailed().get()))
        delivery.dispatch()
        self.api.assert_not_called()
        self.assertEqual(Reminder.objects.get().state, Reminder.State.FINISHED)

    def test_new_reminder_precedes_old_card_edits_in_a_limited_batch(self):
        self.send()
        schedule.mark(self.row.pk, self.family, "skipped")
        self.clock.return_value += timedelta(hours=8)
        delivery.dispatch(limit=1)
        self.assertEqual(len(self.received()), 2)
        self.assertIn("08:05", self.received()[-1]["text"])
        self.assertFalse(self.received("editMessageText"))
        delivery.dispatch(limit=1)
        self.assertIn("Пропущен", self.received("editMessageText")[0]["text"])

    def test_expired_delivery_does_not_use_the_last_slot_for_a_new_reminder(self):
        self.connect()
        delivery.enqueue(AT)
        self.clock.return_value += timedelta(hours=8)
        delivery.dispatch(limit=1)
        self.assertEqual(len(self.received()), 1)
        self.assertIn("08:05", self.received()[0]["text"])
        delivery.dispatch(limit=1)
        self.assertEqual(Reminder.objects.get(intake=self.row).state, Reminder.State.EXPIRED)
        self.assertEqual(len(self.received()), 1)

    def test_schedule_local_midnight_two_recipients_single_delivery(self):
        self.connect()
        self.connect(family=True)
        self.clock.return_value -= timedelta(seconds=1)
        delivery.dispatch()
        self.api.assert_not_called()
        self.clock.return_value = AT
        call_command("telegram_bot", once=True)
        delivery.dispatch()
        self.assertCountEqual([c["chat_id"] for c in self.received()], [1001, 2002])
        self.assertEqual(Reminder.objects.filter(state="sent").count(), 2)
        card = self.received()[0]
        self.assertIn("21.12, 00:05", card["text"])
        self.assertIn("Луна &amp; Марс", card["text"])
        self.assertIn("Тест &lt;А&gt;", card["text"])
        self.assertIn("1 порция", card["text"])
        self.assertIn("&lt;врача&gt;", card["text"])
        buttons = card["reply_markup"]["inline_keyboard"]
        self.assertEqual(buttons[-1][0]["url"], f"https://example.org/intakes/{self.row.pk}/")
        self.assertLessEqual(len(buttons[0][0]["callback_data"].encode()), 64)

    def test_overlapping_workers_do_not_double_send(self):
        self.connect()
        delivery.enqueue(AT)
        pk = Reminder.objects.get().pk
        self.assertIsNotNone(delivery.claim_delivery(pk, AT))
        delivery.dispatch()
        self.api.assert_not_called()
        self.clock.return_value += timedelta(minutes=1)
        delivery.dispatch()
        delivery.deliver(pk)
        self.assertEqual(len(self.received()), 1)
        self.assertFalse(self.received("editMessageText"))
        self.assertEqual(Reminder.objects.get().state, "sent")

    def test_marked_closed_and_cancelled_are_not_sent(self):
        self.connect()
        delivery.enqueue(AT)
        self.assertTrue(schedule.mark(self.row.pk, self.owner, "taken", AT))
        schedule.close(self.rx.pk)
        delivery.dispatch()
        self.clock.return_value += timedelta(hours=8)
        delivery.dispatch()
        self.api.assert_not_called()

    def test_no_backfill_on_late_start_or_resume(self):
        account = self.connect()
        self.clock.return_value += timedelta(minutes=16)
        delivery.dispatch()
        accounts.set_enabled(account, False)
        self.clock.return_value = AT + timedelta(hours=8)
        delivery.dispatch()
        self.clock.return_value += timedelta(seconds=1)
        accounts.set_enabled(account, True)
        delivery.dispatch()
        self.api.assert_not_called()

    def test_telegram_rate_limit_and_retry(self):
        self.connect()
        self.api.side_effect = telegram.TelegramError(429, 60)
        with self.assertLogs("reminders.delivery", level="WARNING"):
            delivery.dispatch()
        self.assertEqual(Reminder.objects.get().next_try, AT + timedelta(minutes=1))
        self.api.side_effect = None
        self.clock.return_value += timedelta(seconds=59)
        delivery.dispatch()
        self.assertEqual(self.api.call_count, 1)
        self.clock.return_value += timedelta(seconds=1)
        delivery.dispatch()
        self.assertEqual(Reminder.objects.get().state, "sent")
        self.assertEqual(self.api.call_count, 2)

    def test_incomplete_response_does_not_stop_delivery_to_other_chats(self):
        self.connect()
        self.connect(family=True)
        self.api.side_effect = [{}, {"message_id": 15}]
        with self.assertLogs("reminders.delivery", level="WARNING"):
            delivery.dispatch()
        self.assertEqual(Reminder.objects.get(state="sent").message_id, 15)
        self.assertGreater(Reminder.objects.get(state="pending").next_try, AT)
        self.api.side_effect = None
        self.clock.return_value += timedelta(seconds=15)
        delivery.dispatch()
        self.assertEqual(Reminder.objects.filter(state="sent").count(), 2)

    def test_rate_limit_beyond_delivery_window_warns_the_user(self):
        self.connect()
        self.api.side_effect = telegram.TelegramError(429, 901)
        with self.assertLogs("reminders.delivery", level="WARNING"):
            delivery.dispatch()
        self.assertEqual(Reminder.objects.get().state, Reminder.State.FAILED)
        self.assertContains(self.client.get(self.url), "не удалось отправить напоминание")
        self.clock.return_value += timedelta(minutes=16)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)

    def test_missed_retry_after_outage_is_reported_as_failed(self):
        self.connect()
        self.api.side_effect = telegram.TelegramError(503)
        with self.assertLogs("reminders.delivery", level="WARNING"):
            delivery.dispatch()
        self.assertEqual(Reminder.objects.get().state, Reminder.State.PENDING)
        self.clock.return_value += delivery.GRACE + timedelta(seconds=1)
        delivery.dispatch()
        self.assertContains(self.client.get(self.url), "не удалось отправить напоминание")
        self.assertEqual(Reminder.objects.get().state, Reminder.State.FAILED)
        self.assertEqual(len(self.received()), 1)

    def test_retry_at_the_exact_delivery_deadline_is_still_allowed(self):
        self.connect()
        self.api.side_effect = [telegram.TelegramError(429, 900), {"message_id": 121}]
        with self.assertLogs("reminders.delivery", level="WARNING"):
            delivery.dispatch()
        self.clock.return_value += delivery.GRACE
        delivery.dispatch()
        self.assertEqual(Reminder.objects.get().state, Reminder.State.SENT)
        self.assertNotContains(self.client.get(self.url), "не удалось отправить напоминание")

    def test_blocked_bot_pauses_delivery_and_does_not_stop_others(self):
        first = self.connect()
        self.connect(family=True)
        self.api.side_effect = [telegram.TelegramError(403), {"message_id": 15}]
        with self.assertLogs("reminders.delivery", level="WARNING"):
            delivery.dispatch()
        first.refresh_from_db()
        self.assertTrue(first.blocked)
        self.assertIsNone(first.enabled_since)
        self.assertEqual(Reminder.objects.filter(state="sent").count(), 1)

    def test_custom_automatic_repeat_and_settings(self):
        account = self.connect()
        data = {"action": "repeat", "account_id": account.pk, "auto_repeat": "on"}
        for minutes in (0, 720):
            form = self.client.post(self.url, {**data, "repeat_minutes": minutes})
            self.assertTrue(form.context["repeat_form"].errors)
        self.client.post(self.url, {**data, "repeat_minutes": 17})
        delivery.dispatch()
        self.assertIn("через 17 мин", str(self.received()[0]))
        repeat = Reminder.objects.get(automatic=True)
        self.assertEqual(repeat.due_at, AT + timedelta(minutes=17))
        self.clock.return_value = repeat.due_at
        delivery.dispatch()
        delivery.dispatch()
        self.assertEqual(len(self.received()), 2)
        self.assertIn("Повторное напоминание", self.received()[-1]["text"])

    def test_manual_delay_replaces_automatic_repeat_and_family_mark_stops_it(self):
        account = self.connect()
        bot.handle_update(press(f"nav:delay30:{account.pk}", 1))
        bot.handle_update(press(f"nav:auto1:{account.pk}", 2))
        delivery.dispatch()
        item = Reminder.objects.get(repeat=False)
        self.clock.return_value += timedelta(minutes=4)
        bot.handle_update(callback(item, "later", 3))
        repeat = Reminder.objects.get(repeat=True)
        self.assertFalse(repeat.automatic)
        self.assertEqual(repeat.due_at, AT + timedelta(minutes=34))
        schedule.mark(self.row.pk, self.family, "skipped")
        self.clock.return_value = repeat.due_at
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)

    def test_disabling_autorepeat_removes_only_pending_automatic_jobs(self):
        account = self.connect()
        accounts.set_repeat(account, 15, True)
        delivery.dispatch()
        self.assertTrue(Reminder.objects.filter(automatic=True).exists())
        accounts.set_repeat(account, 15, False)
        self.assertFalse(Reminder.objects.filter(automatic=True).exists())
        self.assertEqual(Reminder.objects.get().state, Reminder.State.SENT)

    def test_snooze_once_and_only_for_me(self):
        self.connect()
        self.connect(family=True)
        delivery.dispatch()
        item = Reminder.objects.get(subscription__account__chat_id=1001)
        for n in (1, 2):
            bot.handle_update(callback(item, "later", n))
        self.assertEqual(Reminder.objects.filter(repeat=True).count(), 1)
        self.clock.return_value += timedelta(minutes=9)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 2)
        self.clock.return_value += timedelta(minutes=1)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 3)
        self.assertEqual(self.received()[-1]["chat_id"], 1001)
        self.assertNotIn("через 10", str(self.received()[-1]["reply_markup"]))
        self.row.refresh_from_db()
        self.assertEqual(self.row.planned_at, AT)
        self.assertEqual(self.row.status, "planned")

    def test_site_mark_cancels_repeat_and_updates_card(self):
        item = self.send()
        bot.handle_update(callback(item, "later"))
        self.client.post(reverse("intake", args=[self.row.pk]), {"status": "skipped"})
        self.clock.return_value += timedelta(minutes=10)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)
        self.assertIn("Пропущен", self.received("editMessageText")[-1]["text"])
        self.assertIn("owner", self.received("editMessageText")[-1]["text"])

    def test_correction_updates_existing_receipt_without_sending_reason_or_new_reminder(self):
        item = self.send()
        bot.handle_update(callback(item, "taken"))
        bot.handle_update(callback(item, "confirm_taken", 2))
        item.refresh_from_db()
        self.assertEqual(item.state, Reminder.State.FINISHED)
        data = {"revision": 0, "status": "skipped", "reason": "Запись из дневника"}
        self.client.post(reverse("correct_intake", args=[self.row.pk]), data)
        delivery.dispatch()
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)
        edits = self.received("editMessageText")
        self.assertEqual(len(edits), 3)
        self.assertEqual(edits[-1]["message_id"], item.message_id)
        self.assertIn("Пропущен", edits[-1]["text"])
        self.assertIn("Исправлено", edits[-1]["text"])
        self.assertNotIn(data["reason"], edits[-1]["text"])

    def test_late_telegram_reply_does_not_consume_pending_correction(self):
        item = self.send()
        bot.handle_update(callback(item, "taken"))

        def correct_during_edit(*args):
            schedule.correct_mark(
                self.row.pk, self.owner, revision=0, status="skipped", reason="Ошибка"
            )

        with patch("reminders.telegram.edit", side_effect=correct_during_edit):
            bot.handle_update(callback(item, "confirm_taken", 2))
        delivery.dispatch()
        self.assertIn("Исправлено", self.received("editMessageText")[-1]["text"])

    def test_undo_invalidates_old_confirmation_and_repeats_for_every_recipient(self):
        account = self.connect()
        accounts.set_repeat(account, 10, True)
        self.connect(family=True)
        delivery.dispatch()
        item = Reminder.objects.get(subscription__account__chat_id=2002)
        bot.handle_update(callback(item, "later"))
        bot.handle_update(callback(item, "taken", 2))
        item.refresh_from_db()
        self.assertEqual(item.pending_action, "taken")
        self.assertEqual(Reminder.objects.filter(repeat=True, state="pending").count(), 2)
        schedule.mark(self.row.pk, self.owner, "taken", AT)
        schedule.undo_mark(self.row.pk, self.owner, revision=0, reason="Личная причина")
        self.assertFalse(Reminder.objects.filter(state="pending").exists())
        self.assertFalse(Reminder.objects.exclude(pending_action="", confirm_until=None).exists())
        bot.handle_update(callback(item, "confirm_taken", 3))
        bot.handle_update(callback(item, "later", 4))
        self.row.refresh_from_db()
        self.assertEqual((self.row.status, self.row.marked_by), ("planned", None))
        self.assertIn("Без отметки", bot.today(account)[0])
        self.clock.return_value += timedelta(minutes=10)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 2)
        edits = self.received("editMessageText")[-2:]
        self.assertEqual({edit["chat_id"] for edit in edits}, {1001, 2002})
        for edit in edits:
            self.assertIn("Без отметки", edit["text"])
            self.assertNotIn("Личная причина", edit["text"])
            self.assertNotIn(f"{item.pk}:", str(edit["reply_markup"]))
        self.assertFalse(Reminder.objects.exclude(state="finished").exists())

    def test_undo_updates_finished_card_and_next_site_mark_updates_it_again(self):
        item = self.send()
        bot.handle_update(callback(item, "skipped"))
        bot.handle_update(callback(item, "confirm_skipped", 2))
        self.assertEqual(Reminder.objects.get().state, "finished")
        schedule.undo_mark(self.row.pk, self.owner, revision=0, reason="Ошибка")
        delivery.dispatch()
        self.assertIn("Без отметки", self.received("editMessageText")[-1]["text"])
        self.assertTrue(schedule.mark(self.row.pk, self.family, "taken", AT, revision=1))
        bot.handle_update(callback(item, "confirm_skipped", 3))
        delivery.dispatch()
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "taken")
        edit = self.received("editMessageText")[-1]
        self.assertEqual(edit["message_id"], item.message_id)
        self.assertIn("Выполнен", edit["text"])
        self.assertIn("family", edit["text"])
        self.assertEqual(len(self.received()), 1)

    def test_late_undo_receipt_cannot_hide_new_mark_at_same_revision(self):
        item = self.send()
        schedule.mark(self.row.pk, self.family, "skipped")
        schedule.undo_mark(self.row.pk, self.owner, revision=0, reason="Ошибка")

        def mark_during_edit(*args):
            schedule.mark(self.row.pk, self.owner, "taken", AT, revision=1)

        with patch("reminders.telegram.edit", side_effect=mark_during_edit):
            bot.handle_update(callback(item, "later"))
        delivery.dispatch()
        self.assertIn("Выполнен", self.received("editMessageText")[-1]["text"])
        self.assertEqual(len(self.received()), 1)

    def test_undo_during_send_keeps_message_for_edit_without_repeat(self):
        account = self.connect()
        accounts.set_repeat(account, 10, True)

        def send(*args):
            schedule.mark(self.row.pk, self.family, "skipped")
            schedule.undo_mark(self.row.pk, self.owner, revision=0, reason="Ошибка")
            return {"message_id": 91}

        with patch("reminders.telegram.send", side_effect=send) as sending:
            delivery.dispatch()
            delivery.dispatch()
        sending.assert_called_once()
        self.assertEqual(Reminder.objects.get().state, "finished")
        edit = self.received("editMessageText")[-1]
        self.assertEqual(edit["message_id"], 91)
        self.assertIn("Без отметки", edit["text"])

    def test_undo_cancels_queued_but_unsent_reminder(self):
        self.connect()
        delivery.enqueue(AT)
        self.assertEqual(Reminder.objects.get().state, "pending")
        schedule.mark(self.row.pk, self.family, "taken", AT)
        schedule.undo_mark(self.row.pk, self.owner, revision=0, reason="Ошибка")
        delivery.dispatch()
        self.assertEqual(Reminder.objects.get().state, "finished")
        self.api.assert_not_called()

    def test_snoozed_card_can_still_be_marked_without_site(self):
        item = self.send()
        bot.handle_update(callback(item, "later"))
        prompt = self.received("editMessageText")[-1]
        self.assertIn("Повтор в 00:15", prompt["text"])
        self.assertIn("Выполнен", str(prompt["reply_markup"]))
        self.assertNotIn("через 10", str(prompt["reply_markup"]))
        bot.handle_update(callback(item, "taken", 2))
        bot.handle_update(callback(item, "confirm_taken", 3))
        self.clock.return_value += timedelta(minutes=10)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)
        self.assertEqual(len(self.received("editMessageText")), 3)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "taken")

    def test_deleting_course_cancels_pending_and_snoozed_messages(self):
        self.connect()
        delivery.enqueue(AT)
        first = Reminder.objects.get()
        Reminder.objects.create(
            intake=self.row, subscription=first.subscription, repeat=True, due_at=AT, next_try=AT
        )
        url = reverse("delete_course", args=[self.course.pk])
        self.assertEqual(
            self.client.post(
                url, {"confirm": "delete", "version": schedule.deletion_version(self.course)}
            ).json()["due"],
            0,
        )
        delivery.dispatch()
        self.assertEqual(Reminder.objects.filter(state=Reminder.State.FINISHED).count(), 2)
        self.assertFalse(self.received())

    def test_deleting_pet_revokes_pending_messages_and_buttons(self):
        item = self.send()
        bot.handle_update(callback(item, "later"))
        self.pet.delete()
        self.assertFalse(Reminder.objects.exists())
        bot.handle_update(callback(item, "taken", 2))
        self.assertEqual(self.received("answerCallbackQuery")[-1]["text"], bot.UNAVAILABLE)
        self.clock.return_value += timedelta(minutes=10)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)

    def test_revocation_removes_subscription_pending_repeat_and_access(self):
        self.connect(family=True)
        delivery.dispatch()
        item = Reminder.objects.get()
        bot.handle_update(callback(item, "later"))
        self.access.delete()
        self.assertFalse(Subscription.objects.exists())
        self.assertFalse(Reminder.objects.exists())
        bot.handle_update(callback(item, "confirm_taken", 2))
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "planned")
        self.assertEqual(self.received("answerCallbackQuery")[-1]["text"], bot.UNAVAILABLE)
        bot.handle_update(incoming("/today", 2002, 3))
        self.assertNotIn("Луна", self.received()[-1]["text"])


class NavigationTests(ReminderTestCase):
    def test_medication_menu_respects_access_and_shared_reminder(self):
        self.connect(family=True)
        bot.handle_update(incoming("/medications", chat=2002))
        self.assertIn("Тест &lt;А&gt;", self.received()[0]["text"])
        drug = Medication.objects.create(name="Справочник", external_uuid=uuid4())
        Prescription.objects.filter(pk=self.rx.pk).update(medication=drug)
        bot.handle_update(press("nav:medications", 2, chat=2002))
        link = "https://example.org" + reverse("medication", args=[drug.pk])
        self.assertIn(link, str(self.received("editMessageText")[-1]["reply_markup"]))
        delivery.dispatch()
        item = Reminder.objects.get()
        self.assertIn(link, str(self.received()[-1]["reply_markup"]))
        bot.handle_update(callback(item, "taken", 3))
        confirm = callback(item, "confirm_taken", 4)
        bot.handle_update(confirm)
        bot.handle_update(confirm)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "taken")
        self.assertEqual(self.row.marked_by, self.family)
        self.access.delete()
        bot.handle_update(press("nav:medications", 5, chat=2002))
        last = self.received("editMessageText")[-1]
        self.assertNotIn(link, str(last))
        self.assertNotIn("Тест", last["text"])

    def follow(self, message, label, number):
        data = button_data(message, label)
        self.assertLessEqual(len(data.encode()), 64)
        before = len(self.received("editMessageText"))
        bot.handle_update(press(data, number))
        self.assertEqual(self.received("answerCallbackQuery")[-1]["callback_query_id"], str(number))
        self.assertEqual(len(self.received("editMessageText")), before + 1)
        edited = self.received("editMessageText")[-1]
        self.assertEqual(edited["message_id"], 88)
        return edited

    def test_schedule_refresh_and_help_use_one_message(self):
        self.connect()
        bot.handle_update(incoming("/start"))
        menu = self.received()[0]
        self.assertIn("Луна &amp; Марс", menu["text"])
        self.assertEqual(menu["reply_markup"]["inline_keyboard"][0][0]["style"], "primary")
        today = self.follow(menu, "Приёмы на сегодня", 2)
        self.assertIn("Без отметки", today["text"])
        self.assertIn("Тест &lt;А&gt;", today["text"])
        schedule.mark(self.row.pk, self.family, "taken", AT)
        updated = self.follow(today, "Обновить", 3)
        self.assertIn("Выполнен", updated["text"])
        home = self.follow(updated, "Главное меню", 4)
        help_page = self.follow(home, "Как пользоваться", 5)
        self.assertIn("Напомнить через 10 минут", help_page["text"])
        self.assertEqual(self.follow(help_page, "Главное меню", 6)["text"], menu["text"])
        self.assertEqual(len(self.received()), 1)

    def test_guest_can_explore_help_and_return_to_pairing(self):
        bot.handle_update(incoming("/start invalid"))
        start = self.received()[0]
        self.assertIn("Ссылка недействительна", start["text"])
        help_page = self.follow(start, "Что умеет бот", 2)
        self.assertIn("Где отметить приём", help_page["text"])
        self.assertNotIn("Луна", help_page["text"])
        welcome = self.follow(help_page, "Как подключить", 3)
        self.assertIn("Подключить Telegram", welcome["text"])
        self.assertIn("https://example.org/reminders/", str(welcome["reply_markup"]))
        self.assertFalse(TelegramAccount.objects.exists())

    @override_settings(LAPKI_SITE_URL="")
    def test_navigation_without_public_site_or_selected_pets(self):
        bot.handle_update(incoming("/start"))
        welcome = self.received()[0]
        self.assertIn("Подключить Telegram", welcome["text"])
        account = self.connect()
        accounts.set_subscriptions(account, [])
        empty = self.follow(welcome, "Проверить подключение", 2)
        self.assertIn("Сохранить выбор", empty["text"])
        self.assertNotIn("Луна", empty["text"])
        accounts.set_subscriptions(account, [self.pet.pk])
        menu = self.follow(empty, "Обновить", 3)
        today = self.follow(menu, "Приёмы на сегодня", 4)
        self.assertIn("Луна", today["text"])
        home = self.follow(today, "Главное меню", 5)
        settings = self.follow(home, "Настроить напоминания", 6)
        self.assertIn("Как выбрать питомцев", settings["text"])
        for page in (welcome, empty, menu, today, settings):
            for row in page["reply_markup"]["inline_keyboard"]:
                self.assertTrue(row)
                self.assertTrue(all("callback_data" in key for key in row))

    def test_pause_resume_and_disconnect_require_the_current_account(self):
        account = self.connect()
        bot.handle_update(incoming("/menu"))
        settings = self.follow(self.received()[0], "Настроить напоминания", 2)
        self.assertIn("https://example.org/reminders/", str(settings["reply_markup"]))
        paused = self.follow(settings, "Поставить на паузу", 3)
        self.assertContains(self.client.get(self.url), "На паузе")
        self.assertNotIn("Поставить на паузу", str(paused["reply_markup"]))
        enabled = self.follow(paused, "Возобновить", 4)
        self.assertContains(self.client.get(self.url), "Включены")
        self.assertNotIn("Возобновить", str(enabled["reply_markup"]))
        prompt = self.follow(enabled, "Отключить Telegram", 5)
        self.assertEqual(prompt["reply_markup"]["inline_keyboard"][0][0]["style"], "danger")
        cancelled = self.follow(prompt, "Назад", 6)
        self.assertTrue(account.subscriptions.exists())
        prompt = self.follow(cancelled, "Отключить Telegram", 7)
        self.follow(prompt, "Да, отключить", 8)
        self.assertFalse(TelegramAccount.objects.exists())
        self.assertTrue(Intake.objects.filter(pk=self.row.pk).exists())
        current = self.connect()
        self.follow(settings, "Поставить на паузу", 9)
        self.follow(prompt, "Да, отключить", 10)
        current.refresh_from_db()
        self.assertIsNotNone(current.enabled_since)
        self.assertTrue(current.subscriptions.exists())

    def test_navigation_rechecks_access_and_private_chat(self):
        self.connect(family=True)
        bot.handle_update(incoming("/menu", chat=2002))
        data = button_data(self.received()[0], "Приёмы на сегодня")
        forged = press(data, 2, chat=2002)
        forged["callback_query"]["from"]["id"] = 1001
        bot.handle_update(forged)
        self.assertFalse(self.received("editMessageText"))
        self.access.delete()
        bot.handle_update(press(data, 2, chat=2002))
        today = self.received("editMessageText")[-1]
        self.assertNotIn("Луна", today["text"])
        self.assertIn("Настроить напоминания", str(today["reply_markup"]))

    def test_opening_menu_keeps_card_and_receipt_intact(self):
        item = self.send()
        card = self.received()[0]
        update = press(button_data(card, "Главное меню"), 1)
        bot.handle_update(update)
        bot.handle_update(update)
        self.assertEqual(len(self.received()), 2)
        self.assertIn("Главное меню", self.received()[-1]["text"])
        self.assertFalse(self.received("editMessageText"))
        confirm = self.follow(card, "Выполнен", 2)
        receipt = self.follow(confirm, "Да, выполнен", 3)
        bot.handle_update(press(button_data(receipt, "Главное меню"), 4))
        self.assertEqual(len(self.received()), 3)
        self.assertEqual(len(self.received("editMessageText")), 2)
        item.refresh_from_db()
        self.assertEqual(item.state, Reminder.State.FINISHED)
        self.assertEqual(item.intake.status, "taken")

    def test_paused_reminder_explains_how_to_resume(self):
        item = self.send()
        accounts.set_enabled(item.subscription.account, False)
        card = self.received()[0]
        bot.handle_update(press(button_data(card, "Напомнить через"), 1))
        self.assertIn("Возобновите", self.received("answerCallbackQuery")[-1]["text"])
        self.assertFalse(Reminder.objects.filter(repeat=True).exists())
        bot.handle_update(press(button_data(card, "Главное меню"), 2))
        settings = self.follow(self.received()[-1], "Возобновить", 3)
        self.assertIn("Напоминания включены", settings["text"])
        self.assertEqual(item.intake.status, "planned")


class BotTests(ReminderTestCase):
    def test_disputed_time_requires_site_instead_of_telegram_confirmation(self):
        item = self.send()
        # The normal 12-hour button lifetime expires before a full day can elapse.
        with patch.object(delivery, "BUTTON_TTL", timedelta(days=2)):
            self.clock.return_value += timedelta(days=1)
            bot.handle_update(callback(item, "taken"))
            bot.handle_update(callback(item, "confirm_taken", 2))
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "planned")
        self.assertIsNone(self.row.actual_at)
        reply = self.received("editMessageText")[-1]
        self.assertIn("21.12.2026", reply["text"])
        self.assertIn("22.12.2026", reply["text"])
        self.assertIn("на сайте", reply["text"])
        self.assertIn(reverse("intake", args=[self.row.pk]), str(reply["reply_markup"]))
        self.assertNotIn("confirm_taken", str(reply["reply_markup"]))

    def test_today_and_receipt_reject_impossible_mark(self):
        account = self.connect()
        for actual in (AT + timedelta(seconds=2), AT - timedelta(days=2)):
            self.pet.birth_date = DAY - timedelta(days=1)
            self.pet.save()
            self.row.status = "taken"
            self.row.actual_at = actual
            self.row.marked_by = self.owner
            self.row.marked_at = AT
            self.row.save()
            for text in (bot.today(account)[0], messages.receipt(self.row)[0]):
                self.assertIn("Проверить время", text)
                self.assertNotIn("Выполнен", text)
        self.assertIn("owner", messages.receipt(self.row)[0])
        schedule.correct_mark(
            self.row.pk, self.owner, revision=0, status="taken", actual_at=AT, reason="Ошибка"
        )
        self.assertIn("Выполнен", bot.today(account)[0])
        self.assertFalse(Reminder.objects.exists())

    def test_today_limits_long_schedule_without_per_intake_queries(self):
        self.connect(family=True)
        Intake.objects.bulk_create(
            [
                Intake(prescription=self.rx, planned_at=AT + timedelta(minutes=i))
                for i in range(1, 41)
            ]
        )
        with self.assertNumQueries(2):
            text, _ = bot.command_reply(2002, {}, "/today")
        self.assertIn("00:05 · Луна &amp; Марс", text)
        self.assertIn("Остальные приёмы смотрите на сайте.", text)
        self.assertNotIn("08:05", text)
        self.assertLessEqual(len(text), 4096)

    def test_today_and_settings_exclude_unselected_pets(self):
        account = self.connect()
        accounts.set_subscriptions(account, [])
        today, _ = bot.command_reply(1001, {}, "/today")
        settings, _ = bot.command_reply(1001, {}, "/settings")
        self.assertIn("на сегодня нет приёмов", today)
        self.assertIn("не выбраны", settings)
        self.assertNotIn("Луна", today + settings)

    def test_incomplete_callback_cannot_confirm_or_consume_the_update(self):
        item = self.send()
        bot.handle_update(callback(item, "skipped"))
        incomplete = callback(item, "confirm_skipped", 2)
        del incomplete["callback_query"]["id"]
        bot.handle_update(incomplete)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "planned")
        self.assertFalse(BotUpdate.objects.filter(pk=2).exists())
        bot.handle_update(callback(item, "confirm_skipped", 2))
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "skipped")

    def test_unsupported_updates_are_ignored_before_saving_or_replying(self):
        self.connect()
        message = incoming("/stop")["message"]
        for event in (
            {"message": "unexpected"},
            {"message": {**message, "chat": None}},
            {"message": {**message, "from": None}},
            {"message": {**message, "text": []}},
            {"message": {**message, "text": "обычный текст"}},
            {"callback_query": [1]},
            {"callback_query": {"id": "1", "data": None, "message": message}},
            {"callback_query": {"id": "2", "message": None}},
            {"message": message, "update_id": 2**63},
        ):
            with self.subTest(event=event):
                bot.handle_update({"update_id": 1, **event})
        self.assertTrue(TelegramAccount.objects.exists())
        self.assertFalse(BotUpdate.objects.exists())
        self.api.assert_not_called()

    def test_failed_mark_can_be_retried_with_the_same_update(self):
        item = self.send()
        bot.handle_update(callback(item, "taken", 1))
        update = callback(item, "confirm_taken", 2)
        with (
            patch.object(schedule, "mark", side_effect=OperationalError),
            self.assertRaises(OperationalError),
        ):
            bot.handle_update(update)
        self.assertFalse(BotUpdate.objects.filter(pk=2).exists())
        bot.handle_update(update)
        bot.handle_update(update)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "taken")
        self.assertEqual(len(self.received("answerCallbackQuery")), 2)

    def test_failed_command_retries_but_lost_reply_does_not_repeat_the_change(self):
        account = self.connect()
        update = incoming("/pause")
        with (
            patch.object(accounts, "set_enabled", side_effect=OperationalError),
            self.assertRaises(OperationalError),
        ):
            bot.handle_update(update)
        self.assertFalse(BotUpdate.objects.exists())
        self.api.side_effect = telegram.TelegramError(503)
        with self.assertLogs("reminders.bot", level="WARNING"):
            bot.handle_update(update)
        account.refresh_from_db()
        self.assertIsNone(account.enabled_since)
        accounts.set_enabled(account, True)
        bot.handle_update(update)
        account.refresh_from_db()
        self.assertEqual(account.enabled_since, AT)
        self.assertEqual(len(self.received()), 1)

    def test_confirm_requires_recent_matching_choice(self):
        item = self.send()
        bot.handle_update(callback(item, "confirm_taken", 1))
        bot.handle_update(callback(item, "taken", 2))
        bot.handle_update(callback(item, "confirm_skipped", 3))
        bot.handle_update(callback(item, "back", 4))
        bot.handle_update(callback(item, "confirm_taken", 5))
        bot.handle_update(callback(item, "taken", 6))
        self.clock.return_value += timedelta(minutes=6)
        bot.handle_update(callback(item, "confirm_taken", 7))
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "planned")

    def test_confirm_taken_from_bot_and_sync_other_chat(self):
        url = reverse("intake_state", args=[self.row.pk])
        version = self.client.get(url).json()["version"]
        self.connect()
        self.connect(family=True)
        delivery.dispatch()
        item = Reminder.objects.get(subscription__account__chat_id=2002)
        bot.handle_update(callback(item, "taken"))
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "planned")
        self.assertIn("Записать выполнение", self.received("editMessageText")[0]["text"])
        bot.handle_update(callback(item, "back", 2))
        self.clock.return_value += timedelta(minutes=2)
        bot.handle_update(callback(item, "taken", 3))
        bot.handle_update(callback(item, "confirm_taken", 4))
        self.row.refresh_from_db()
        self.assertEqual(self.row.actual_at, self.clock.return_value)
        self.assertEqual(self.row.marked_by, self.family)
        self.assertEqual(self.row.status, "taken")
        delivery.dispatch()
        edited = self.received("editMessageText")
        self.assertTrue(any("Выполнен" in m["text"] and m["chat_id"] == 1001 for m in edited))
        self.assertEqual(len(self.received("answerCallbackQuery")), 4)
        self.assertContains(self.client.get(reverse("intake", args=[self.row.pk])), "family")
        state = self.client.get(url, headers={"X-Intake-Version": version}).json()
        self.assertEqual(
            (state["status"], state["marked_by"], state["revision"]), ("taken", "family", 0)
        )
        self.assertNotIn("Сохранить отметку", state["html"])

    def test_skip_and_replayed_update_do_not_overwrite(self):
        item = self.send()
        bot.handle_update(callback(item, "skipped"))
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "planned")
        payload = callback(item, "confirm_skipped", 2)
        bot.handle_update(payload)
        bot.handle_update(payload)
        bot.handle_update(callback(item, "confirm_taken", 3))
        self.assertEqual(len(self.received("answerCallbackQuery")), 3)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "skipped")
        self.assertIsNone(self.row.actual_at)
        self.assertFalse(schedule.mark(self.row.pk, self.family, "taken", AT))

    def test_rejects_foreign_chat_wrong_message_sender_and_inactive_user(self):
        item = self.send()
        bot.handle_update(callback(item, "confirm_taken", chat=4321))
        wrong = callback(item, "confirm_skipped", 2)
        wrong["callback_query"]["message"]["message_id"] += 1
        bot.handle_update(wrong)
        wrong = callback(item, "confirm_skipped", 3)
        wrong["callback_query"]["from"]["id"] = 4321
        bot.handle_update(wrong)
        self.owner.is_active = False
        self.owner.save()
        bot.handle_update(callback(item, "confirm_taken", 4))
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "planned")
        self.assertFalse(self.received("editMessageText"))

    def test_old_buttons_do_not_change_journal(self):
        item = self.send()
        self.clock.return_value += timedelta(hours=12)
        bot.handle_update(callback(item, "confirm_taken"))
        self.assertIn("Проверьте журнал", self.received("editMessageText")[-1]["text"])
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "planned")

    def test_closed_buttons_do_not_change_journal(self):
        item = self.send()
        bot.handle_update(callback(item, "skipped"))
        schedule.close(self.rx.pk)
        bot.handle_update(callback(item, "confirm_skipped", 2))
        self.assertIn("закрыто", self.received("editMessageText")[-1]["text"])
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "planned")

    def test_bot_commands_and_site_share_settings(self):
        account = self.connect()
        bot.handle_update(incoming("/today"))
        self.assertIn("Луна &amp; Марс", self.received()[-1]["text"])
        self.assertIn("08:05", self.received()[-1]["text"])
        bot.handle_update(incoming("/pause", number=2))
        self.assertContains(self.client.get(self.url), "На паузе")
        self.client.post(self.url, {"action": "resume", "account_id": account.pk})
        account.refresh_from_db()
        self.assertEqual(account.enabled_since, AT)
        self.client.post(self.url, {"action": "pause", "account_id": account.pk})
        bot.handle_update(incoming("/resume", number=3))
        self.assertContains(self.client.get(self.url), "Включены")
        bot.handle_update(incoming("/stop", number=4))
        self.assertFalse(TelegramAccount.objects.exists())
        self.assertFalse(Subscription.objects.exists())

    def test_webhook_and_dispatch_have_separate_secrets_and_require_post(self):
        self.connect()
        client = Client(enforce_csrf_checks=True)
        webhook = reverse("telegram_webhook")
        dispatch = reverse("telegram_dispatch")
        for path in (webhook, dispatch):
            self.assertEqual(client.get(path).status_code, 405)
            self.assertEqual(client.post(path).status_code, 403)
        header = {"HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN": SETTINGS["TELEGRAM_WEBHOOK_SECRET"]}
        self.assertEqual(client.post(dispatch, **header).status_code, 403)
        self.assertEqual(
            client.post(webhook, "oops", "application/json", **header).status_code, 400
        )
        for _ in range(2):
            self.assertEqual(
                client.post(webhook, incoming("/today"), "application/json", **header).status_code,
                204,
            )
        self.assertEqual(BotUpdate.objects.count(), 1)
        self.assertEqual(len(self.received()), 1)
        result = client.post(dispatch, HTTP_X_LAPKI_KEY=SETTINGS["TELEGRAM_DISPATCH_SECRET"])
        self.assertEqual(result.status_code, 204)
        self.assertEqual(len(self.received()), 2)

    @override_settings(TELEGRAM_DISPATCH_SECRET="", TELEGRAM_WEBHOOK_SECRET="")
    def test_empty_secrets_never_allow_public_access(self):
        for url in ("telegram_webhook", "telegram_dispatch"):
            self.assertEqual(self.client.post(reverse(url)).status_code, 403)

    def test_configure_webhook_and_register_commands(self):
        self.api.return_value = {"username": "LapkiTestBot"}
        call_command("telegram_bot", set_webhook=True, stdout=StringIO())
        commands = self.received("setMyCommands")[0]["commands"]
        self.assertEqual(commands[0]["command"], "menu")
        self.assertNotIn("stop", [entry["command"] for entry in commands])
        self.assertEqual(
            self.received("setWebhook")[0]["url"], "https://example.org/telegram/webhook/"
        )
        self.assertEqual(self.received("setWebhook")[0]["secret_token"], "w" * 36)


@override_settings(**SETTINGS)
class PollingTests(ReminderFixtures, TransactionTestCase):
    # The worker closes old connections on every iteration, including the first.
    def setUp(self):
        self.setUpTestData()
        super().setUp()

    @patch("reminders.management.commands.telegram_bot.time")
    def test_poll_acknowledges_after_processing_and_dispatches_without_visitors(self, timer):
        self.connect()
        timer.monotonic.return_value = 0

        def telegram_response(method, **kwargs):
            if method == "getMe":
                return {"username": "LapkiTestBot"}
            if method == "getUpdates":
                if "offset" not in kwargs:
                    self.assertEqual(kwargs["timeout"], 10)
                    timer.monotonic.return_value = 9.2
                    return [None, {}, incoming("/settings", number=22)]
                self.assertEqual(kwargs["offset"], 23)
                self.assertEqual(kwargs["timeout"], 1)
                raise KeyboardInterrupt
            return {"message_id": 88}

        self.api.side_effect = telegram_response
        call_command("telegram_bot", stdout=StringIO())
        self.assertEqual(len(self.received()), 2)
        self.assertEqual(Reminder.objects.get().state, "sent")
        self.assertTrue(BotUpdate.objects.filter(pk=22).exists())

    @patch("reminders.management.commands.telegram_bot.time")
    def test_poll_dispatches_between_minute_cleanups(self, timer):
        self.connect()
        self.clock.return_value = AT - timedelta(seconds=10)
        timer.monotonic.return_value = 0
        accounts.start_pairing(self.other)
        Pairing.objects.update(expires_at=AT)
        BotUpdate.objects.create(pk=7)
        BotUpdate.objects.update(received_at=AT - timedelta(days=2))

        def telegram_response(method, **kwargs):
            if method == "getMe":
                return {"username": "LapkiTestBot"}
            if method == "getUpdates":
                elapsed = timer.monotonic.return_value
                if elapsed == 60:
                    raise KeyboardInterrupt
                if elapsed == 10:
                    self.assertEqual(len(self.received()), 1)
                    self.assertTrue(Pairing.objects.exists())
                timer.monotonic.return_value += 10
                self.clock.return_value += timedelta(seconds=10)
                return []
            return {"message_id": 88}

        self.api.side_effect = telegram_response
        call_command("telegram_bot", stdout=StringIO())
        self.assertEqual(len(self.received()), 1)
        self.assertFalse(Pairing.objects.exists())
        self.assertFalse(BotUpdate.objects.exists())
        self.assertEqual(DispatchStatus.objects.get().checked_at, self.clock.return_value)

    def test_bad_bot_information_stops_startup_with_a_command_error(self):
        for replies in ([{}], [{"username": "LapkiTestBot"}, True, None]):
            with self.subTest(replies=replies):
                self.api.side_effect = replies
                with self.assertRaises(CommandError):
                    call_command("telegram_bot", stdout=StringIO())

    @override_settings(TELEGRAM_BOT_TOKEN="")
    def test_missing_credentials_stop_worker(self):
        with self.assertRaises(CommandError):
            call_command("telegram_bot")
        self.api.assert_not_called()


@override_settings(**SETTINGS)
class ApiTests(SimpleTestCase):
    def setUp(self):
        telegram._opener.cache_clear()
        self.addCleanup(telegram._opener.cache_clear)

    @patch("reminders.telegram.build_opener")
    def test_api_reuses_opener_with_separate_requests_and_timeouts(self, opener):
        request = opener.return_value.open
        request.side_effect = [
            BytesIO(b'{"ok":true,"result":[]}'),
            BytesIO(b'{"ok":true,"result":{"message_id":123}}'),
        ]
        self.assertEqual(telegram.call("getUpdates", request_timeout=16, offset=10), [])
        telegram.send(101, "Проверка")
        opener.assert_called_once_with(telegram.NoRedirect)
        poll, send = request.call_args_list
        self.assertEqual(poll.kwargs["timeout"], 16)
        self.assertEqual(send.kwargs["timeout"], 8)
        self.assertEqual(json.loads(poll.args[0].data), {"offset": 10})
        self.assertIn("Проверка".encode(), send.args[0].data)
        self.assertNotIn("offset", json.loads(send.args[0].data))

    @patch("reminders.telegram.build_opener")
    def test_incomplete_error_responses_raise_a_transport_error(self, opener):
        request = opener.return_value.open
        for response in (
            {"ok": False, "error_code": 429, "parameters": None},
            {"ok": False, "description": None, "parameters": {"retry_after": "unknown"}},
            {"ok": False, "error_code": "bad response", "parameters": {"retry_after": -1}},
        ):
            with self.subTest(response=response):
                request.return_value = BytesIO(json.dumps(response).encode())
                with self.assertRaises(telegram.TelegramError) as failure:
                    telegram.call("editMessageText")
                self.assertIsInstance(failure.exception.status, int)
                self.assertEqual(failure.exception.retry_after, 0)

    @patch("reminders.telegram.build_opener")
    def test_send_uses_post_and_json(self, opener):
        request = opener.return_value.open
        request.return_value = BytesIO(b'{"ok":true,"result":{"message_id":123}}')
        self.assertEqual(telegram.send(101, "Проверка"), {"message_id": 123})
        sent = request.call_args.args[0]
        self.assertEqual(sent.get_method(), "POST")
        self.assertTrue(sent.full_url.endswith("/sendMessage"))
        self.assertEqual(json.loads(sent.data)["text"], "Проверка")

    @patch("reminders.telegram.build_opener")
    def test_transport_failure_and_429_do_not_expose_bot_token(self, opener):
        request = opener.return_value.open
        request.side_effect = URLError("dummy-token")
        with self.assertRaises(telegram.TelegramError) as failure:
            telegram.call("getMe")
        self.assertNotIn("dummy-token", str(failure.exception))
        body = BytesIO(b'{"ok":false,"error_code":429,"parameters":{"retry_after":42}}')
        request.side_effect = HTTPError("dummy-token", 429, "err", {}, body)
        with self.assertRaises(telegram.TelegramError) as failure:
            telegram.call("getMe")
        self.assertEqual(failure.exception.retry_after, 42)
        self.assertNotIn("dummy-token", str(failure.exception))
