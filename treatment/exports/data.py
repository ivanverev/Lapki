"""Present the site's report as typed tables. All times are local wall times."""

import re
from datetime import date, datetime
from decimal import Decimal

from django.utils import timezone


def local(value):
    return timezone.localtime(value).replace(tzinfo=None) if value else None


def display(value):
    if value is None or value == "":
        return "—"
    if isinstance(value, datetime):
        return f"{value:%d.%m.%Y %H:%M}"
    if isinstance(value, date):
        return f"{value:%d.%m.%Y}"
    if isinstance(value, (Decimal, float)):
        return f"{value:f}".rstrip("0").rstrip(".").replace(".", ",")
    # XML-based formats reject control characters even in escaped strings.
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(value))


def schedule_text(rx):
    return "\n".join(f"{days} в {hour:%H:%M}" for days, hour in rx.times)


class Tables:
    def __init__(self, report):
        self.pet = report["pet"]
        self.report = report
        self.created = local(report["as_of"])
        self.prescriptions = report["prescriptions"]
        self.courses = {rx.course_id: rx.course for rx in self.prescriptions}
        self.groups = {
            pk: group for group in report["by_medicine"] for pk in group["prescription_ids"]
        }
        self.weight = next(
            (n.weight_kg for n in reversed(report["notes"]) if n.weight_kg is not None), None
        )

    def overview(self):
        r = self.report
        rows = [
            ("Сервис", "Лапки"),
            ("Питомец", self.pet.name),
            ("Вид", self.pet.get_species_display()),
            ("Порода", self.pet.breed or "Не указана"),
            ("Дата рождения", self.pet.birth_date),
            ("Возраст", r["pet_age"] or "Нет данных"),
            ("Пол", self.pet.get_sex_display()),
            ("Стерилизация или кастрация", self.pet.get_neuter_status_display()),
            ("Аллергии", self.pet.allergies),
            ("Хронические заболевания", self.pet.chronic_conditions),
            ("Последний вес за период, кг", self.weight),
            ("С", r["start"]),
            ("По", r["end"]),
            ("Курс", r["course"].title if r["course"] else "Все курсы"),
            ("Сформирован", self.created),
            ("Время", timezone.get_current_timezone_name()),
            ("Наступило без отменённых", r["total"]),
            ("Выполнено", r["counts"]["taken"]),
            ("Пропущено", r["counts"]["skipped"]),
            ("Без отметки", r["counts"]["due"]),
            ("Выполнение, %", r["percent"]),
            ("Медиана задержки, мин", r["delay"]),
            ("Изменение веса, кг", r["delta"]),
        ]
        if r["time_warning"]:
            rows.append(("Внимание", r["time_warning"]))
        return rows

    def medicines(self):
        for m in self.report["by_medicine"]:
            name = m["name"]
            if m["invalid"]:
                name += f"\nПроверить время · {m['invalid']}"
            yield name, m["total"], m["taken"], m["skipped"], m["due"], m["percent"]

    def medicine_name(self, rx):
        return rx.medicine_name + self.groups.get(rx.pk, {}).get("suffix", "")

    def history(self, *, with_progress=False):
        for _, entries in self.report["timeline"]:
            for event in entries:
                if "row" in event:
                    row = event["row"]
                    rx = row.prescription
                    values = (
                        local(row.planned_at),
                        rx.course.title,
                        self.medicine_name(rx),
                        rx.dose_text,
                        event["label"] + (f". {event['problem']}" if event["problem"] else ""),
                        local(row.actual_at),
                        event["delay"],
                        row.revision,
                        str(row.marked_by) if row.marked_by else "",
                        local(row.marked_at),
                    )
                    if with_progress:
                        yield (*values, self.groups.get(rx.pk, {}).get("percent"))
                    else:
                        yield values

    def notes(self):
        for note in self.report["notes"]:
            yield (
                local(note.observed_at),
                note.weight_kg,
                note.get_appetite_display(),
                note.get_activity_display(),
                note.note,
                str(note.author),
            )

    def summary(self):
        r = self.report
        counts = r["counts"]
        if not r["timeline"] and not self.prescriptions:
            return "За выбранный период записей нет."
        if not r["total"]:
            return "За период нет наступивших приёмов для расчёта выполнения."
        return (
            f"Выполнено {counts['taken']} из {r['total']} наступивших приёмов "
            f"({display(r['percent'])}%). Пропущено {counts['skipped']}, "
            f"без отметки {counts['due']}. Отменённые приёмы исключены из расчёта."
        )


MEDICINES = ["Препарат", "Наступило", "Выполнено", "Пропущено", "Без отметки", "Выполнение, %"]
HISTORY = [
    "План",
    "Курс",
    "Препарат",
    "Доза",
    "Статус",
    "Фактически",
    "Отклонение, мин",
    "Исправлений",
    "Кто отметил",
    "Отметка",
]
NOTES = ["Наблюдение", "Вес, кг", "Аппетит", "Активность", "Комментарий", "Автор"]
