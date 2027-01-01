"""Present the site's report as typed tables. Observation tables use local time. Weight chart coordinates use UTC."""

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.utils import timezone

from pets.zones import repeated, zone_name


def local(value, zone):
    if not value:
        return None
    at = timezone.localtime(value, zone)
    return f"{at:%d.%m.%Y %H:%M} UTC{at:%z}" if repeated(at) else at.replace(tzinfo=None)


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
    return (
        zone_name(rx.course.schedule_zone)
        + ("\n" + rx.saved_release if rx.saved_release else "")
        + "\n"
        + "\n".join(f"{days} в {hour:%H:%M}" for days, hour in rx.times)
    )


class Tables:
    def __init__(self, report):
        self.pet = report["pet"]
        self.report = report
        self.zone = ZoneInfo(report["report_zone"])
        self.zone_label = zone_name(self.zone)
        self.created = self.local(report["as_of"])
        self.prescriptions = report["prescriptions"]
        self.courses = {c.pk: c for c in report["report_courses"]}
        self.groups = {
            pk: group for group in report["by_medicine"] for pk in group["prescription_ids"]
        }
        self.weight = next(
            (n.weight_kg for n in reversed(report["notes"]) if n.weight_kg is not None), None
        )

    def local(self, value):
        return local(value, self.zone)

    @staticmethod
    def chart_time(value):
        # Excel stores numeric dates without an offset.
        return value.astimezone(UTC).replace(tzinfo=None)

    def course_state(self, course):
        return course.period_state_on(timezone.localdate(self.report["as_of"], course.zone))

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
            ("Время", self.zone_label),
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
        suffix = self.groups.get(rx.pk, {}).get("suffix", "")
        if (
            sum(
                other.medicine_name.casefold() == rx.medicine_name.casefold()
                for other in self.prescriptions
            )
            > 1
            and "назначение №" not in suffix
        ):
            suffix += f" · назначение №{rx.pk}"
        return rx.medicine_name + suffix

    def timestamp(self, value, mode):
        if not value:
            return None
        if mode == "csv":
            return value.astimezone(self.zone).isoformat()
        if mode == "xlsx" and repeated(at := value.astimezone(self.zone)):
            return f"{at:%d.%m.%Y %H:%M:%S UTC%z}"
        return self.local(value)

    def history(self, *, with_progress=False, mode=None):
        for _, entries in self.report["timeline"]:
            for event in entries:
                if "row" in event:
                    row = event["row"]
                    rx = row.prescription
                    values = (
                        self.timestamp(row.planned_at, mode),
                        rx.course.title,
                        self.medicine_name(rx),
                        rx.dose_text,
                        event["label"] + (f". {event['problem']}" if event["problem"] else ""),
                        self.timestamp(row.actual_at, mode),
                        event["delay"],
                        row.revision,
                        str(row.marked_by) if row.marked_by else "",
                        self.timestamp(row.marked_at, mode),
                    )
                    if mode == "xlsx":
                        values += tuple(
                            self.chart_time(t) if t else None
                            for t in (row.planned_at, row.actual_at, row.marked_at)
                        )
                    if with_progress:
                        percent = self.groups.get(rx.pk, {}).get("percent")
                        yield (*values, percent if percent is not None else "—")
                    else:
                        yield values

    def notes(self, mode=None):
        for note in self.report["notes"]:
            yield (
                self.timestamp(note.observed_at, mode),
                note.weight_kg,
                note.get_appetite_display(),
                note.get_activity_display(),
                note.note,
                str(note.author),
                *((self.chart_time(note.observed_at),) if mode == "xlsx" else ()),
            )

    def summary(self):
        r = self.report
        counts = r["counts"]
        if self.courses and not self.prescriptions:
            return "За выбранный период нет опубликованных назначений и приёмов."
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
