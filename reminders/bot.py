"""Handlers shared by long polling and the HTTPS webhook."""

import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from html import escape

from django.db import transaction
from django.utils import timezone

from treatment.models import Intake
from treatment.services import schedule
from treatment.services.calendar import accessible

from . import accounts, delivery, messages, telegram
from .models import BotUpdate, Reminder, TelegramAccount

logger = logging.getLogger(__name__)

CONNECT = "Откройте «Напоминания» в Лапках и создайте ссылку для подключения Telegram."
UNAVAILABLE = "Приём недоступен. Проверьте расписание на сайте."


def settings_button():
    return messages.site_button("Настроить в Лапках ↗", "reminders")


def command_reply(chat_id, sender, text):
    parts = text.strip().split(maxsplit=1)
    name = parts[0].split("@")[0].lower()
    account = TelegramAccount.objects.filter(chat_id=chat_id, user__is_active=True).first()
    if name == "/start" and len(parts) == 2:
        if account:
            return "Telegram уже подключён. Для отключения используйте /stop.", None
        code = accounts.claim(parts[1], chat_id, sender.get("username", ""))
        if code:
            instructions = (
                f"🐾 <b>Подключение к Лапкам</b>\n\nВаш код · <code>{code}</code>\n"
                "Вернитесь в ту вкладку Лапок, где создали ссылку, и введите там код. "
                "Никому не передавайте код. "
                "Если вы не начинали подключение, проигнорируйте сообщение."
            )
            return instructions, None
        return "Ссылка недействительна или уже использована. " + CONNECT, settings_button()
    if not account:
        return CONNECT, settings_button()
    if name == "/stop":
        account.delete()
        return "Telegram отвязан. Журнал приёмов на сайте сохранён.", None
    if name in ("/pause", "/resume"):
        enabled = name == "/resume"
        accounts.set_enabled(account, enabled)
        return (
            "Напоминания возобновлены."
            if enabled
            else "Напоминания на паузе. Для запуска — /resume.",
            settings_button(),
        )
    if name == "/today":
        day = timezone.localdate()
        rows = (
            Intake.objects.filter(
                prescription__course__pet__in=accounts.active_pets(account),
                planned_at__gte=schedule.midnight(day),
                planned_at__lt=schedule.midnight(day + timedelta(days=1)),
            )
            .exclude(status="cancelled")
            .select_related("prescription__course__pet")
            .only(
                "status",
                "planned_at",
                "prescription__course__pet__name",
                "prescription__medicine_name",
                "prescription__dose_text",
            )
        )
        return (
            messages.today_text(rows[:40].iterator(chunk_size=10), day),
            messages.site_button("Сегодня в Лапках ↗", "today"),
        )
    status = "включены" if account.enabled_since else "на паузе"
    names = accounts.active_pets(account).values_list("name", flat=True)[:20]
    pets = ", ".join(escape(name) for name in names)
    summary = (
        f"🐾 <b>Лапки</b> · Напоминания {status}\n"
        f"Питомцы · {pets or 'не выбраны'}\nВремя Екатеринбурга (UTC+5)\n\n{messages.HELP}"
    )
    return summary, settings_button()


@dataclass
class Reply:
    answer: str
    edit: tuple | None = None
    finished_id: int | None = None


def current_card(item, action=None):
    repeat_at = None
    if not item.repeat:
        repeat_at = (
            Reminder.objects.filter(
                subscription_id=item.subscription_id, intake_id=item.intake_id, repeat=True
            )
            .values_list("due_at", flat=True)
            .first()
        )
    return messages.card(item, action, repeat_at)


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
    if action.startswith("confirm_"):
        status = action.removeprefix("confirm_")
        if status != item.pending_action or not item.confirm_until or now >= item.confirm_until:
            return Reply("Выберите результат ещё раз.", current_card(item))
        saved = schedule.mark(row.pk, account.user, status, now if status == "taken" else None)
        current = accessible(account.user).filter(pk=row.pk).first()
        if not current:
            return Reply(UNAVAILABLE)
        answer = "Отметка сохранена." if saved else "Приём уже отмечен."
        return Reply(answer, messages.receipt(current), item.pk)
    choice = action if action in ("taken", "skipped") else ""
    if choice or item.pending_action:
        item.pending_action = choice
        item.confirm_until = now + timedelta(minutes=5) if choice else None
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
    return Reply("", current_card(item, action))


def handle_update(update):
    if not isinstance(update, dict) or not telegram.valid_id(update.get("update_id")):
        return
    callback = update.get("callback_query")
    if callback is not None:
        if (
            not isinstance(callback, dict)
            or not isinstance(callback.get("id"), str)
            or not callback["id"]
            or not isinstance(callback.get("data"), str)
        ):
            return
        message = callback.get("message")
        if not isinstance(message, dict) or not telegram.valid_id(message.get("message_id")):
            return
        sender = callback.get("from")
    else:
        message = update.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("text"), str):
            return
        if not message["text"].startswith("/"):
            return
        sender = message.get("from")
    chat = message.get("chat")
    if not isinstance(chat, dict) or not isinstance(sender, dict):
        return
    chat_id = chat.get("id")
    if (
        chat.get("type") != "private"
        or not telegram.valid_id(chat_id)
        or not chat_id
        or not telegram.valid_id(sender.get("id"))
        or sender.get("id") != chat_id
        or sender.get("is_bot")
        or not isinstance(sender.get("username", ""), str)
    ):
        return
    # Commit the update ID together with the action. Network I/O stays outside the lock.
    with transaction.atomic():
        if not BotUpdate.objects.get_or_create(pk=update["update_id"])[1]:
            return
        if callback:
            message_id = message["message_id"]
            reply = apply_action(chat_id, message_id, callback["data"])
        else:
            text, buttons = command_reply(chat_id, sender, message["text"])
    try:
        if callback:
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
        else:
            telegram.send(chat_id, text, buttons)
    except telegram.TelegramError as error:
        if error.status == 403:
            TelegramAccount.objects.filter(chat_id=chat_id).update(enabled_since=None, blocked=True)
        logger.warning("Telegram reply: %s", error)
