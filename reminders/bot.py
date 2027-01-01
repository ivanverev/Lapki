"""Handlers shared by long polling and the HTTPS webhook."""

import logging
import re
from dataclasses import dataclass
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from treatment.models import Intake, Prescription
from treatment.services import schedule
from treatment.services.calendar import accessible

from . import accounts, delivery, digests, messages, telegram
from .models import BotUpdate, Reminder, TelegramAccount

logger = logging.getLogger(__name__)

UNAVAILABLE = "Приём недоступен. Проверьте расписание на сайте."


def active_account(chat_id):
    return (
        TelegramAccount.objects.select_related("user__time_preference")
        .filter(chat_id=chat_id, user__is_active=True)
        .first()
    )


def today(account):
    with timezone.override(account.zone):
        return _today(account)


def _today(account):
    from pets.civil import civil_dates

    now = timezone.now()
    day = timezone.localdate(now)
    rows = (
        Intake.objects.plan()
        .filter(
            civil_dates(day, day + timedelta(days=1)),
            prescription__course__pet__in=accounts.active_pets(account),
        )
        .select_related("prescription__course__pet")
        .only(
            "status",
            "planned_at",
            "prescription__course__pet__name",
            "actual_at",
            "marked_at",
            "prescription__course__pet__birth_date",
            "prescription__closed_at",
            "prescription__medicine_name",
            "prescription__dose_text",
        )
    )
    return messages.today(rows[:40].iterator(chunk_size=10), day, now)


def account_reply(account, page):
    if page == "help":
        return messages.help_screen(connected=bool(account))
    if not account:
        return messages.connect()
    if page == "today":
        return today(account)
    if page == "medications":
        now = timezone.now()
        rows = (
            Prescription.objects.filter(
                course__pet__in=accounts.active_pets(account),
                course__deleted_at=None,
                published_at__isnull=False,
                closed_at=None,
                start_date__lte=now.date() + timedelta(days=1),
                end_date__gte=now.date() - timedelta(days=1),
            )
            .select_related("course__pet")
            .order_by("course__pet__name", "pk")
        )
        return messages.medications(
            rx
            for rx in rows.iterator()
            if rx.start_date <= timezone.localdate(now, rx.course.zone) <= rx.end_date
        )
    if page == "stop":
        account.delete()
        return messages.connect("Telegram отключён. Журнал приёмов на сайте сохранён.")
    if page in ("pause", "resume"):
        accounts.set_enabled(account, page == "resume")
        page = "settings"
    names = accounts.active_pets(account).values_list("name", flat=True)[:20]
    return messages.menu(account, names, settings=page == "settings")


def command_reply(chat_id, sender, text):
    parts = text.strip().split(maxsplit=1)
    name = parts[0].split("@")[0].lower().removeprefix("/")
    account = active_account(chat_id)
    if name == "start" and len(parts) == 2:
        if account:
            text, buttons = account_reply(account, "settings")
            return "Telegram уже подключён.\n\n" + text, buttons
        code = accounts.claim(parts[1], chat_id, sender.get("username", ""))
        if code:
            return messages.pairing(code)
        return messages.connect("Ссылка недействительна или уже использована. Создайте новую.")
    return account_reply(account, name)


@dataclass
class Reply:
    answer: str
    edit: tuple | None = None
    finished_id: int | None = None
    send: tuple | None = None
    revision: int = 0
    status: str = ""


def navigate(chat_id, data):
    account = active_account(chat_id)
    if data == "open":
        return Reply("", send=account_reply(account, "menu"))
    if data == "check":
        if not account:
            # Keep the one-time code visible while the user finishes pairing on the site.
            return Reply(
                "Сначала подтвердите код на сайте. Если он устарел, создайте новую ссылку."
            )
        return Reply("Telegram подключён.", account_reply(account, "menu"))
    if data in ("menu", "today", "medications", "settings", "help"):
        return Reply("", account_reply(account, data))
    if data == "refresh":
        return Reply("Расписание обновлено." if account else "", account_reply(account, "today"))
    if data == "pets":
        return Reply("Список обновлён." if account else "", account_reply(account, "menu"))

    action, _, account_id = data.partition(":")
    account_id, _, token = account_id.partition(":")
    if not account or account_id != str(account.pk):
        return Reply("Подключение изменилось. Проверьте настройки.", account_reply(account, "menu"))
    if action == "digests":
        return Reply("", messages.digest_menu(account, digests.KINDS))
    toggle, _, kind = action.partition("_")
    if toggle in ("on", "off") and kind in digests.KINDS:
        if token != messages.digest_token(account, kind):
            return Reply(
                "Настройки изменились. Проверьте время.",
                messages.digest_menu(account, digests.KINDS),
            )
        field = kind + "_time"
        when = digests.KINDS[kind][1] if toggle == "on" else None
        setattr(account, field, when)
        account.save(update_fields=[field])
        return Reply("Настройки сохранены.", messages.digest_menu(account, digests.KINDS))
    if action in ("delay5", "delay10", "delay15", "delay30", "delay60", "auto0", "auto1"):
        minutes = int(action[5:]) if action.startswith("delay") else account.repeat_minutes
        automatic = action == "auto1" if action.startswith("auto") else account.auto_repeat
        accounts.set_repeat(account, minutes, automatic)
        return Reply("Настройки сохранены.", account_reply(account, "settings"))
    if action == "disconnect":
        return Reply("", messages.disconnect_prompt(account))
    if action == "confirm_disconnect":
        return Reply("Telegram отключён.", account_reply(account, "stop"))
    if action in ("pause", "resume"):
        answer = "Напоминания на паузе." if action == "pause" else "Напоминания возобновлены."
        return Reply(answer, account_reply(account, action))
    return Reply("Откройте меню заново с помощью /menu.")


def current_card(item, action=None):
    repeat_at = None
    if not item.repeat:
        repeat_at = (
            Reminder.objects.filter(
                subscription_id=item.subscription_id,
                intake_id=item.intake_id,
                repeat=True,
                automatic=False,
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

    with timezone.override(item.subscription.account.zone):
        return _apply_action(item, action)


def _apply_action(item, action):
    now = timezone.now()
    row = item.intake
    account = item.subscription.account
    if not delivery.actionable(row, now):
        answer = "Проверьте итог в сообщении."
        if row.status == Intake.Status.PLANNED and (
            row.revision or now >= row.planned_at + delivery.BUTTON_TTL
        ):
            answer = "Откройте приём в календаре на сайте."
        return Reply(
            answer, messages.receipt(row), item.pk, revision=row.revision, status=row.status
        )
    if action.startswith("confirm_"):
        status = action.removeprefix("confirm_")
        if status != item.pending_action or not item.confirm_until or now >= item.confirm_until:
            return Reply("Выберите результат ещё раз.", current_card(item))
        try:
            saved = schedule.mark(row.pk, account.user, status, now if status == "taken" else None)
        except ValidationError as error:
            return Reply(
                "Отметка не сохранена. Проверьте время в форме на сайте.",
                messages.mark_error(row, error.messages[0]),
            )
        current = accessible(account.user).filter(pk=row.pk).first()
        if not current:
            return Reply(UNAVAILABLE)
        answer = "Отметка сохранена." if saved else "Приём уже отмечен."
        return Reply(
            answer,
            messages.receipt(current),
            item.pk,
            revision=current.revision,
            status=current.status,
        )
    choice = action if action in ("taken", "skipped") else ""
    if choice or item.pending_action:
        item.pending_action = choice
        item.confirm_until = now + timedelta(minutes=5) if choice else None
        item.save(update_fields=["pending_action", "confirm_until"])
    if action == "later":
        if not account.enabled_since:
            return Reply("Напоминания на паузе. Возобновите их в главном меню.")
        at = now + timedelta(minutes=account.repeat_minutes)
        skip = item.subscription.skip_through
        if (
            item.repeat
            or (skip and row.planned_at <= skip)
            or at >= row.planned_at + delivery.BUTTON_TTL
        ):
            return Reply("Повтор недоступен.")
        repeat, _ = Reminder.objects.get_or_create(
            subscription=item.subscription,
            intake=row,
            repeat=True,
            defaults={
                "due_at": at,
                "next_try": at,
                "family_rule_id": item.family_rule_id,
                "family_alert": item.family_rule_id is not None,
            },
        )
        if repeat.state != Reminder.State.PENDING or repeat.attempts:
            return Reply("Повтор уже использован.")
        if repeat.automatic:
            repeat.automatic = False
            repeat.due_at = repeat.next_try = at
            repeat.save(update_fields=["automatic", "due_at", "next_try"])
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
            data = callback["data"]
            if data.startswith("nav:"):
                reply = navigate(chat_id, data.removeprefix("nav:"))
            else:
                reply = apply_action(chat_id, message_id, data)
        else:
            text, buttons = command_reply(chat_id, sender, message["text"])
    try:
        if callback:
            try:
                telegram.call(
                    "answerCallbackQuery", callback_query_id=callback["id"], text=reply.answer
                )
            finally:
                if reply.send:
                    telegram.send(chat_id, *reply.send)
                if reply.edit:
                    if data.startswith("nav:"):
                        telegram.edit(chat_id, message_id, *reply.edit)
                    else:
                        delivery.edit_card(
                            int(data.partition(":")[0]),
                            chat_id,
                            message_id,
                            reply.edit,
                            reply.status or Intake.Status.PLANNED,
                            reply.revision,
                            finish=bool(reply.finished_id),
                        )
        else:
            telegram.send(chat_id, text, buttons)
    except telegram.TelegramError as error:
        if error.status == 403:
            account = TelegramAccount.objects.filter(chat_id=chat_id).first()
            if account:
                accounts.set_enabled(account, False, blocked=True)
        logger.warning("Telegram reply: %s", error)
