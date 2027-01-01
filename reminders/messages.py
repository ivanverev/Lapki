from html import escape, unescape

from django.utils import timezone

from pets.zones import offset_hint, zone_name
from treatment.services.schedule import recorded_time_error

from . import telegram

COMMANDS = {
    "menu": "Главное меню",
    "today": "Приёмы на сегодня",
    "medications": "Медикаменты питомцев",
    "settings": "Настроить напоминания",
    "help": "Как пользоваться ботом",
}


def visible_length(line):
    """Count formatted list entries before adding the title and footer reserve."""
    plain = unescape(line.replace("<b>", "").replace("</b>", ""))
    return len(plain.encode("utf-16-le")) // 2


def button(label, data, style=None):
    result = {"text": label, "callback_data": data}
    if style:
        result["style"] = style
    return result


def site_button(label, view, *args, style=None):
    url = telegram.site_url(view, *args)
    if not url:
        return []
    link = {"text": label, "url": url}
    if style:
        link["style"] = style
    return [[link]]


def home_button():
    return button("🏠 Главное меню", "nav:menu")


def today_button():
    return button("📅 Приёмы на сегодня", "nav:today", "primary")


def settings_button():
    return button("⚙️ Настроить напоминания", "nav:settings")


def check_button(style="primary"):
    return button("🔄 Проверить подключение", "nav:check", style)


def connect(notice=""):
    text = (
        "🐾 <b>Лапки · Подключение</b>\n\n"
        f"{notice or 'Буду напоминать о лекарствах и помогу отмечать приёмы в журнале.'}\n\n"
        "1. На сайте откройте <b>Напоминания → Подключить Telegram</b>.\n"
        "2. Перейдите по ссылке и нажмите «Запустить».\n"
        "3. Вернитесь на сайт, введите код из чата и выберите питомцев. "
        "Нажмите «Подтвердить подключение»."
    )
    site = site_button("Открыть Лапки ↗", "reminders", style="primary")
    return text, [
        *site,
        [check_button(None if site else "primary")],
        [button("❓ Что умеет бот", "nav:help")],
    ]


def pairing(code):
    text = (
        "🐾 <b>Лапки · Подключение</b>\n\n"
        f"Ваш код · <code>{code}</code>\n\n"
        "Введите его в той вкладке Лапок, где создали ссылку. Выберите питомцев "
        "и нажмите «Подтвердить подключение». Затем вернитесь сюда.\n\n"
        "Никому не передавайте код. Если вы не начинали подключение, "
        "проигнорируйте сообщение."
    )
    return text, [[check_button()]]


def menu(account, names, *, settings=False):
    pets = ", ".join(escape(name) for name in names)
    title = "⚙️ Настройки напоминаний" if settings else "🐾 Лапки · Главное меню"
    status = "🔔 Напоминания включены" if account.enabled_since else "🔕 Напоминания на паузе"
    if not pets and account.enabled_since:
        status = "🔕 Нет подписок"
    text = f"<b>{title}</b>\n\n{status}\nПитомцы · {pets or 'не выбраны'}"
    select = site_button("🐾 Выбрать питомцев ↗", "reminders", style=None if pets else "primary")
    if not pets or (settings and not select):
        text += (
            "\n\n<b>Как выбрать питомцев</b>\n"
            "На сайте откройте «Напоминания», отметьте питомцев и нажмите «Сохранить выбор»."
        )
    resume = button("🔔 Возобновить напоминания", f"nav:resume:{account.pk}", "success")
    text += f"\n\nЧасовой пояс · {zone_name(account.zone)}"
    if not settings:
        if pets:
            buttons = [[today_button()], [button("💊 Медикаменты питомцев", "nav:medications")]]
        else:
            buttons = [*select, [button("🔄 Обновить список", "nav:pets")]]
        if not account.enabled_since:
            buttons.append([resume])
        buttons += [[settings_button()], [button("❓ Как пользоваться", "nav:help")]]
        return text, buttons

    auto = "включён" if account.auto_repeat else "выключен"
    text += (
        f"\n\nПовтор через {account.repeat_minutes} мин · автоповтор {auto}."
        "\nТочный интервал можно указать на сайте в разделе «Напоминания»."
    )
    if account.enabled_since:
        toggle = button("⏸ Поставить на паузу", f"nav:pause:{account.pk}")
        text += "\n\nНа паузе новые сообщения не приходят. Выбор питомцев сохраняется."
    else:
        toggle = resume
        text += "\n\nПосле возобновления напомню о следующих приёмах."
    return text, [
        [
            button(f"{minutes} мин", f"nav:delay{minutes}:{account.pk}")
            for minutes in (5, 10, 15, 30, 60)
        ],
        [
            button(
                "Отключить автоповтор" if account.auto_repeat else "Включить автоповтор",
                f"nav:auto{int(not account.auto_repeat)}:{account.pk}",
            )
        ],
        [button("📅 План и сводки", f"nav:digests:{account.pk}")],
        [toggle],
        *select,
        [button("🔌 Отключить Telegram", f"nav:disconnect:{account.pk}")],
        [home_button()],
    ]


def digest_token(account, kind):
    from django.core.signing import Signer

    return Signer(salt="telegram.digest").signature(
        f"{account.pk}:{account.zone}:{kind}:{getattr(account, kind + '_time')}"
    )[:16]


def digest_menu(account, kinds):
    lines = [
        f"<b>План и сводки</b> · {zone_name(account.zone)}",
        "Выберите сообщения для подписанных питомцев. Изменить время можно на сайте.",
        (
            "Недельный отчёт приходит в понедельник. Об окончании курса предупрежу "
            "накануне, для однодневного курса — в день приёма."
        ),
    ]
    buttons = []
    for kind, (title, default) in kinds.items():
        when = getattr(account, kind + "_time")
        label = (
            f"Отключить · {title} {when:%H:%M}" if when else f"Включить · {title} {default:%H:%M}"
        )
        buttons.append(
            [
                button(
                    label,
                    f"nav:{'off' if when else 'on'}_{kind}:{account.pk}:{digest_token(account, kind)}",
                )
            ]
        )
    buttons += site_button("Настроить время ↗", "reminders")
    buttons.append([button("‹ Назад к настройкам", "nav:settings")])
    return "\n\n".join(lines), buttons


def disconnect_prompt(account):
    text = (
        "🔌 <b>Отключить Telegram?</b>\n\n"
        "Напоминания перестанут приходить. Чтобы получать их снова, "
        "придётся заново подключить чат и выбрать питомцев. "
        "Все отметки останутся в журнале."
    )
    return text, [
        [button("Да, отключить", f"nav:confirm_disconnect:{account.pk}", "danger")],
        [button("‹ Назад к настройкам", "nav:settings")],
    ]


def help_screen(*, connected):
    text = (
        "❓ <b>Как пользоваться Лапками</b>\n\n"
        "<b>Когда придёт сообщение?</b>\n"
        "В назначенное время покажу кличку питомца, препарат и дозу из расписания.\n\n"
        "<b>Где отметить приём?</b>\n"
        "В самом напоминании нажмите «Выполнен» или «Пропущен» и подтвердите выбор. "
        "Чтобы указать другое время, откройте приём на сайте.\n\n"
        "<b>Как отложить напоминание?</b>\n"
        "Нажмите «Напомнить через 10 минут» или выберите другой интервал в настройках. "
        "Там же можно включить один автоповтор при отсутствии отметки. "
        "Время в календаре сохранится."
    )
    if not connected:
        return text, [[button("🔗 Как подключить Telegram", "nav:menu", "primary")]]
    text += (
        "\n\n<b>Как сделать паузу или сменить питомцев?</b>\n"
        "Нажмите «Настроить напоминания».\n\n"
        "Команда /menu всегда открывает главное меню."
    )
    return text, [[today_button()], [settings_button()], [home_button()]]


def connection_test():
    text = (
        "🐾 <b>Лапки · Проверка связи</b>\n\n"
        "Telegram подключён. Это тестовое сообщение, отметка не нужна."
    )
    return text, [[today_button()], [home_button()]]


def appointment(row):
    rx = row.prescription
    pet = escape(rx.course.pet.name)
    when = timezone.localtime(row.planned_at)
    return (
        f"🐾 <b>{pet}</b> · {when:%d.%m, %H:%M}{offset_hint(when)} ({zone_name(timezone.get_current_timezone_name())})\n\n"
        f"💊 <b>{escape(rx.medicine_name)}</b>\nДоза · {escape(rx.dose_text)}"
    )


def medications(rows):
    lines = ["💊 <b>Действующие назначения</b>"]
    buttons = []
    length = visible_length(lines[0])
    for i, rx in enumerate(rows, start=1):
        line = (
            f"<b>{i}. {escape(rx.course.pet.name)}</b> · {escape(rx.medicine_name)}"
            f"\n{escape(rx.dose_text)} · до {rx.end_date:%d.%m.%Y} ({zone_name(rx.course.schedule_zone)})"
        )
        length += 2 + visible_length(line)
        if i > 20 or length > 3700:
            lines.append("Остальные назначения смотрите в карточках питомцев.")
            break
        lines.append(line)
        if rx.medication_id:
            buttons += site_button(f"{i}. Карточка препарата ↗", "medication", rx.medication_id)
    if len(lines) == 1:
        lines.append("У выбранных питомцев нет действующих назначений.")
    buttons.append([home_button()])
    return "\n\n".join(lines), buttons


def appointment_links(row):
    if row.prescription.course.deleted_at:
        return [[button("🏠 Главное меню", "nav:open")]]
    # Open a separate menu so the original card and its actions stay in the chat.
    return [
        [button("🏠 Главное меню", "nav:open")],
        *site_button("Открыть приём ↗", "intake", row.pk),
        *(
            site_button("Карточка препарата ↗", "medication", row.prescription.medication_id)
            if row.prescription.medication_id
            else []
        ),
    ]


def card(reminder, action=None, repeat_at=None):
    with timezone.override(reminder.subscription.account.zone):
        return _card(reminder, action, repeat_at)


def _card(reminder, action, repeat_at):
    row = reminder.intake
    title = "Повторное напоминание" if reminder.repeat else "Приём по графику"
    if reminder.family_rule_id:
        primary = escape(reminder.family_rule.responsible.account.user.get_username())
        title = f"Нет отметки · Ответственный — {primary}"
    if repeat_at:
        title = f"⏰ Повтор в {timezone.localtime(repeat_at):%H:%M}{offset_hint(repeat_at)} · График не изменён"
    text = f"<b>{title}</b>\n{appointment(row)}"
    if reminder.family_rule_id:
        text += "\n\nУточните у ответственного, был ли приём. В журнале пока нет отметки."
    if row.prescription.directions:
        text += f"\n\n{escape(row.prescription.directions)}"
    buttons = []

    def choice(label, action, style=None):
        return button(label, f"{reminder.pk}:{action}", style)

    if action in ("taken", "skipped"):
        question = (
            "Записать выполнение сейчас? Для другого времени откройте приём на сайте."
            if action == "taken"
            else "Записать пропуск этого приёма?"
        )
        text += f"\n\n<b>{question}</b>\nИсправить или отменить отметку может владелец на сайте."
        confirm = (
            choice("Да, выполнен", "confirm_taken", "success")
            if action == "taken"
            else choice("Да, пропущен", "confirm_skipped", "danger")
        )
        buttons.append([confirm, choice("‹ Назад", "back")])
    else:
        buttons.append([choice("✅ Выполнен", "taken", "success"), choice("⏭ Пропущен", "skipped")])
        if not reminder.repeat and not repeat_at:
            minutes = reminder.subscription.account.repeat_minutes
            buttons.append([choice(f"⏰ Напомнить через {minutes} мин", "later")])
    buttons += appointment_links(row)
    return text, buttons


def mark_error(row, reason):
    text = (
        f"<b>Отметка не сохранена</b>\n{appointment(row)}\n\n"
        f"{escape(reason)} Откройте приём в календаре на сайте и проверьте время."
    )
    return text, appointment_links(row)


CHECK_TIME = "Проверить время · Исправьте на сайте"


def receipt(row):
    if recorded_time_error(row, timezone.now()):
        result = CHECK_TIME
    elif row.status == "taken":
        result = f"✅ Выполнен · {timezone.localtime(row.actual_at):%d.%m, %H:%M}{offset_hint(row.actual_at)}"
    elif row.status == "skipped":
        result = "Пропущен"
    elif row.status == "cancelled":
        result = "Приём отменён"
    elif row.revision:
        result = "Без отметки · Отметка отменена"
    elif row.prescription.closed_at:
        result = "Назначение закрыто · Без отметки. Уточните результат на сайте."
    else:
        result = "Без отметки · Проверьте журнал на сайте"
    text = f"<b>{result}</b>\n{appointment(row)}"
    if row.revision and row.status == "planned":
        text += "\n\nНовую отметку можно поставить на сайте. Повторного напоминания не будет."
    elif row.revision and row.marked_by_id:
        text += f"\n\nИсправлено · {escape(row.marked_by.username)} · правка №{row.revision}"
    elif row.marked_by_id:
        text += f"\n\nОтметку внёс пользователь {escape(row.marked_by.username)}."
    return text, appointment_links(row)


def today(rows, day, as_of):
    lines = [f"📅 <b>Приёмы на {day:%d.%m}</b> · {zone_name(timezone.get_current_timezone_name())}"]
    length = visible_length(lines[0])
    for row in rows:
        rx = row.prescription
        label = CHECK_TIME if recorded_time_error(row, as_of) else row.label_at(as_of)
        if rx.closed_at:
            label += " · Назначение закрыто"
        line = (
            f"<b>{timezone.localtime(row.planned_at):%H:%M}{offset_hint(row.planned_at)} · {escape(rx.course.pet.name)}</b>"
            f" · {label}\n{escape(rx.medicine_name)} · {escape(rx.dose_text)}"
        )
        # The 40th row signals overflow. Reserve room for the morning heading and footer.
        length += 2 + visible_length(line)
        if len(lines) > 39 or length > 3700:
            lines.append("Список сокращён. Остальные приёмы смотрите на сайте.")
            break
        lines.append(line)
    buttons = [[button("🔄 Обновить", "nav:refresh")]]
    buttons += site_button("Открыть день на сайте ↗", "today")
    if len(lines) == 1:
        lines.append("У выбранных питомцев на сегодня нет приёмов.")
        buttons.append([settings_button()])
    else:
        lines.append("<i>Отметить приём можно в напоминании или на сайте.</i>")
    buttons.append([home_button()])
    return "\n\n".join(lines), buttons
