"""Handlers shared by long polling and the HTTPS webhook."""

import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from html import escape

from django.db import transaction
from django.utils import timezone

from treatment.services import schedule
from treatment.services.calendar import accessible

from . import accounts, delivery, messages, telegram
from .models import BotUpdate, Reminder, TelegramAccount

logger = logging.getLogger(__name__)

CONNECT = "Откройте «Напоминания» в Лапках и создайте ссылку для подключения Telegram."
UNAVAILABLE = "Приём недоступен. Проверьте расписание на сайте."


def settings_button():
    return messages.site_button("Настроить в Лапках ↗", "reminders")


def command(chat_id, sender, text):
    parts = text.strip().split(maxsplit=1)
    if not parts:
        return
    name = parts[0].split("@")[0].lower()
    account = (
        TelegramAccount.objects.select_related("user")
        .filter(chat_id=chat_id, user__is_active=True)
        .first()
    )
    if name == "/start" and len(parts) == 2:
        if account:
            telegram.send(chat_id, "Telegram уже подключён. Для отключения используйте /stop.")
            return
        code = accounts.claim(parts[1], chat_id, sender.get("username", ""))
        if code:
            telegram.send(
                chat_id,
                f"🐾 <b>Подключение к Лапкам</b>\n\nВаш код · <code>{code}</code>\n"
                "Вернитесь в ту вкладку Лапок, где создали ссылку, и введите там код. "
                "Никому не передавайте код. "
                "Если вы не начинали подключение, проигнорируйте сообщение.",
            )
        else:
            telegram.send(
                chat_id,
                "Ссылка недействительна или уже использована. " + CONNECT,
                settings_button(),
            )
        return
    if not account:
        telegram.send(chat_id, CONNECT, settings_button())
        return
    if name == "/stop":
        account.delete()
        telegram.send(chat_id, "Telegram отвязан. Журнал приёмов на сайте сохранён.")
    elif name in ("/pause", "/resume"):
        enabled = name == "/resume"
        accounts.set_enabled(account, enabled)
        telegram.send(
            chat_id,
            "Напоминания возобновлены."
            if enabled
            else "Напоминания на паузе. Для запуска — /resume.",
            settings_button(),
        )
    elif name == "/today":
        day = timezone.localdate()
        rows = (
            accessible(account.user)
            .filter(
                prescription__course__pet__in=accounts.active_pets(account),
                planned_at__gte=schedule.midnight(day),
                planned_at__lt=schedule.midnight(day + timedelta(days=1)),
            )
            .exclude(status="cancelled")
        )
        telegram.send(
            chat_id,
            messages.today_text(list(rows[:40]), day),
            messages.site_button("Сегодня в Лапках ↗", "today"),
        )
    else:
        status = "включены" if account.enabled_since else "на паузе"
        pets = ", ".join(escape(p.name) for p in accounts.active_pets(account)[:20])
        telegram.send(
            chat_id,
            f"🐾 <b>Лапки</b> · Напоминания {status}\n"
            f"Питомцы · {pets or 'не выбраны'}\nВремя Екатеринбурга (UTC+5)\n\n{messages.HELP}",
            settings_button(),
        )


@dataclass
class Reply:
    answer: str
    edit: tuple | None = None
    finished_id: int | None = None


@transaction.atomic
def apply_action(chat_id, message_id, data):
    match = re.fullmatch(
        r"([0-9]{1,18}):(taken|skipped|confirm_taken|confirm_skipped|back|later)", data
    )
    if not match:
        return Reply(UNAVAILABLE)
    pk, action = match.groups()
    item = (
        delivery.detailed()
        .select_for_update()
        .filter(
            pk=pk,
            message_id=message_id,
            subscription__account__chat_id=chat_id,
            state=Reminder.State.SENT,
        )
        .first()
    )
    if not item or not delivery.has_access(item):
        return Reply(UNAVAILABLE)

    now = timezone.now()
    row = item.intake
    account = item.subscription.account
    if not delivery.actionable(row, now):
        return Reply("Проверьте итог в сообщении.", messages.receipt(row), item.pk)
    repeat_at = None
    if not item.repeat:
        repeat_at = (
            Reminder.objects.filter(
                subscription_id=item.subscription_id, intake_id=row.pk, repeat=True
            )
            .values_list("due_at", flat=True)
            .first()
        )
    if action.startswith("confirm_"):
        status = action.removeprefix("confirm_")
        if status != item.pending_action or not item.confirm_until or now >= item.confirm_until:
            return Reply("Выберите результат ещё раз.", messages.card(item, repeat_at=repeat_at))
        saved = schedule.mark(row.pk, account.user, status, now if status == "taken" else None)
        current = accessible(account.user).filter(pk=row.pk).first()
        if not current:
            return Reply(UNAVAILABLE)
        answer = "Отметка сохранена." if saved else "Приём уже отмечен."
        return Reply(answer, messages.receipt(current), item.pk)
    item.pending_action = action if action in ("taken", "skipped") else ""
    item.confirm_until = now + timedelta(minutes=5) if item.pending_action else None
    item.save(update_fields=["pending_action", "confirm_until"])
    if action == "later":
        if (
            item.repeat
            or not account.enabled_since
            or now + delivery.SNOOZE >= row.planned_at + delivery.BUTTON_TTL
        ):
            return Reply("Повтор недоступен.")
        at = now + delivery.SNOOZE
        repeat, _ = Reminder.objects.get_or_create(
            subscription=item.subscription,
            intake=row,
            repeat=True,
            defaults={"due_at": at, "next_try": at},
        )
        return Reply("Повтор запланирован.", messages.card(item, repeat_at=repeat.due_at))
    return Reply("", messages.card(item, action, repeat_at))


def handle_update(update):
    if not isinstance(update, dict) or type(update.get("update_id")) is not int:
        return
    callback = update.get("callback_query")
    event = callback or update.get("message") or {}
    message = event.get("message", {}) if callback else event
    sender = event.get("from", {})
    chat = message.get("chat", {})
    chat_id = chat.get("id")
    if (
        chat.get("type") != "private"
        or type(chat_id) is not int
        or chat_id <= 0
        or sender.get("id") != chat_id
        or sender.get("is_bot")
    ):
        return
    if not BotUpdate.objects.get_or_create(pk=update["update_id"])[1]:
        return
    try:
        if callback:
            message_id = message.get("message_id")
            reply = apply_action(chat_id, message_id, callback.get("data", ""))
            try:
                telegram.call(
                    "answerCallbackQuery", callback_query_id=callback["id"], text=reply.answer
                )
            finally:
                if reply.edit:
                    telegram.edit(chat_id, message_id, *reply.edit)
                    if reply.finished_id:
                        Reminder.objects.filter(pk=reply.finished_id).update(
                            state=Reminder.State.FINISHED
                        )
        elif message.get("text", "").startswith("/"):
            command(chat_id, sender, message["text"])
    except telegram.TelegramError as error:
        if error.status == 403:
            TelegramAccount.objects.filter(chat_id=chat_id).update(enabled_since=None, blocked=True)
        logger.warning("Telegram reply: %s", error)
