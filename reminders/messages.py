from html import escape

from django.utils import timezone

from . import telegram

COMMANDS = {
    "today": "Приёмы на сегодня",
    "settings": "Мои напоминания",
    "pause": "Поставить на паузу",
    "resume": "Возобновить напоминания",
    "stop": "Отвязать Telegram от сайта",
    "help": "Как пользоваться ботом",
}
HELP = "\n".join(f"/{name} — {label}" for name, label in COMMANDS.items())


def site_button(label, view, *args):
    url = telegram.site_url(view, *args)
    return [[{"text": label, "url": url}]] if url else []


def appointment(row):
    rx = row.prescription
    pet = escape(rx.course.pet.name)
    when = timezone.localtime(row.planned_at)
    return (
        f"🐾 <b>{pet}</b> · {when:%d.%m, %H:%M} (Екатеринбург)\n\n"
        f"💊 <b>{escape(rx.medicine_name)}</b>\nДоза · {escape(rx.dose_text)}"
    )


def card(reminder, action=None, repeat_at=None):
    row = reminder.intake
    title = "Повторное напоминание" if reminder.repeat else "Приём по графику"
    if repeat_at:
        title = f"⏰ Повтор в {timezone.localtime(repeat_at):%H:%M} · График не изменён"
    text = f"<b>{title}</b>\n{appointment(row)}"
    if row.prescription.directions:
        text += f"\n\n{escape(row.prescription.directions)}"
    buttons = []

    def button(label, choice):
        return {"text": label, "callback_data": f"{reminder.pk}:{choice}"}

    if action in ("taken", "skipped"):
        question = (
            "Записать выполнение сейчас? Для другого времени откройте приём на сайте."
            if action == "taken"
            else "Записать пропуск этого приёма?"
        )
        text += f"\n\n<b>{question}</b>\nИзменить отметку после сохранения нельзя."
        label = "Да, выполнен" if action == "taken" else "Да, пропущен"
        buttons.append([button(label, f"confirm_{action}"), button("Назад", "back")])
    else:
        buttons.append([button("✅ Выполнен", "taken"), button("Пропущен", "skipped")])
        if not reminder.repeat and not repeat_at:
            buttons.append([button("⏰ Напомнить через 10 минут", "later")])
    buttons += site_button("Открыть приём ↗", "intake", row.pk)
    return text, buttons


def receipt(row):
    if row.status == "taken":
        result = f"✅ Выполнен · {timezone.localtime(row.actual_at):%d.%m, %H:%M}"
    elif row.status == "skipped":
        result = "Пропущен"
    elif row.status == "cancelled":
        result = "Приём отменён"
    elif row.prescription.closed_at:
        result = "Назначение закрыто"
    else:
        result = "Без отметки · Проверьте журнал на сайте"
    text = f"<b>{result}</b>\n{appointment(row)}"
    if row.marked_by_id:
        text += f"\n\nОтметку внёс пользователь {escape(row.marked_by.username)}."
    return text, site_button("Открыть приём ↗", "intake", row.pk)


def today_text(rows, day):
    lines = [f"📅 <b>Приёмы на {day:%d.%m}</b> · Екатеринбург"]
    length = len(lines[0])
    for row in rows:
        rx = row.prescription
        line = (
            f"<b>{timezone.localtime(row.planned_at):%H:%M} · {escape(rx.course.pet.name)}</b>\n"
            f"{escape(rx.medicine_name)} · {escape(rx.dose_text)} · {row.label}"
        )
        length += len(line)
        if len(lines) > 39 or length > 3700:
            lines.append("Остальные приёмы смотрите на сайте.")
            break
        lines.append(line)
    if len(lines) == 1:
        lines.append("У выбранных питомцев на сегодня нет приёмов.")
    return "\n\n".join(lines)
