import time
from math import ceil

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError, close_old_connections, reset_queries

from reminders import bot, delivery, messages, telegram

UPDATES = ["message", "callback_query"]
DISPATCH_INTERVAL = 10
MAINTENANCE_INTERVAL = 60


class Command(BaseCommand):
    help = "Получать команды Telegram и отправлять напоминания по расписанию."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--once", action="store_true", help="Один проход рассылки без опроса")
        mode.add_argument("--set-webhook", action="store_true", help="Включить HTTPS webhook")
        mode.add_argument("--delete-webhook", action="store_true", help="Отключить webhook")

    def handle(self, *args, **options):
        if not telegram.configured():
            raise CommandError("Задайте TELEGRAM_BOT_TOKEN и TELEGRAM_BOT_USERNAME в .env.")
        if settings.LAPKI_SITE_URL and not telegram.site_url("today"):
            raise CommandError("LAPKI_SITE_URL должен быть вида https://example.com.")
        if options["once"]:
            delivery.dispatch()
            return
        try:
            me = telegram.call("getMe")
            if not isinstance(me, dict) or not isinstance(me.get("username"), str):
                raise telegram.TelegramError()
            if me["username"].lower() != settings.TELEGRAM_BOT_USERNAME.lower():
                raise CommandError("Имя бота не соответствует токену. Проверьте .env.")
            if options["delete_webhook"]:
                telegram.call("deleteWebhook")
                self.stdout.write("Webhook отключён.")
                return
            telegram.call(
                "setMyCommands",
                commands=[
                    {"command": name, "description": label}
                    for name, label in messages.COMMANDS.items()
                ],
            )
            if options["set_webhook"]:
                self.webhook()
                return
            webhook = telegram.call("getWebhookInfo")
            if not isinstance(webhook, dict):
                raise telegram.TelegramError()
            if webhook.get("url"):
                raise CommandError("Для бота уже настроен webhook. Опрос не запущен.")
            self.stdout.write(
                f"@{me['username']} · Опрос и отправка запущены. Для остановки Ctrl+C."
            )
            self.poll()
        except telegram.TelegramError as error:
            raise CommandError(str(error)) from None
        except KeyboardInterrupt:
            self.stdout.write("Опрос остановлен.")

    def webhook(self):
        url = telegram.site_url("telegram_webhook")
        secret = settings.TELEGRAM_WEBHOOK_SECRET
        if (
            not url
            or not telegram.valid_secret(secret)
            or secret == settings.TELEGRAM_DISPATCH_SECRET
        ):
            raise CommandError("Проверьте LAPKI_SITE_URL и отдельный секрет webhook.")
        telegram.call(
            "setWebhook", url=url, secret_token=secret, allowed_updates=UPDATES, max_connections=1
        )
        self.stdout.write("Webhook подключён. Настройте запуск рассылки каждую минуту.")

    def poll(self):
        offset = None
        next_dispatch = 0
        next_maintenance = 0
        while True:
            close_old_connections()
            if settings.DEBUG:
                # Polling has no HTTP request boundary to clear Django's SQL log.
                reset_queries()
            try:
                now = time.monotonic()
                if now >= next_dispatch:
                    maintenance = now >= next_maintenance
                    delivery.dispatch(maintenance=maintenance)
                    now = time.monotonic()
                    next_dispatch = now + DISPATCH_INTERVAL
                    if maintenance:
                        next_maintenance = now + MAINTENANCE_INTERVAL
                # A command arriving just before dispatch must not restart a full wait.
                timeout = ceil(next_dispatch - now)
                updates = telegram.call(
                    "getUpdates",
                    request_timeout=timeout + 6,
                    timeout=timeout,
                    allowed_updates=UPDATES,
                    **({"offset": offset} if offset is not None else {}),
                )
                if not isinstance(updates, list):
                    raise telegram.TelegramError()
                for update in updates:
                    if not isinstance(update, dict) or not telegram.valid_id(
                        update.get("update_id")
                    ):
                        continue
                    bot.handle_update(update)
                    offset = update["update_id"] + 1
            except telegram.TelegramError as error:
                if error.status in (401, 404, 409):
                    raise
                self.stderr.write(str(error))
                time.sleep(max(5, error.retry_after))
            except OperationalError:
                self.stderr.write("Нет доступа к базе. Повтор через 5 секунд.")
                time.sleep(5)
