from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from pets.charts import weight_chart
from pets.civil import civil_dates, civil_intervals
from pets.models import Observation, Pet
from pets.zones import BIRTH_ZONE

from ..models import STATUS_LABELS, Course, Intake, Prescription
from .schedule import recorded_time_error

INVALID_LABEL = "Проверить время"


@dataclass
class ReportData:
    pet: Pet
    animals: list[Pet]
    course: Course | None
    courses: list[Course]
    prescriptions: list[Prescription]
    rows: list[Intake]
    notes: list[Observation]
    start: date
    end: date
    as_of: datetime
    report_zone: str


def time_problems(rows, as_of):
    return {row.pk: reason for row in rows if (reason := recorded_time_error(row, as_of))}


def count_by_day(elapsed, problems):
    daily = {}
    for row in elapsed:
        day = timezone.localdate(row.planned_at)
        counts = daily.setdefault(
            day, {"day": day, "taken": 0, "skipped": 0, "due": 0, "invalid": 0}
        )
        status = "due" if row.status == Intake.Status.PLANNED else row.status
        counts["invalid" if row.pk in problems else status] += 1
    return list(daily.values())


def published_prescriptions(courses, start_date, end_date, event_ids):
    return (
        Prescription.objects.filter(
            # Source and report dates can be two days apart across the date line.
            Q(pk__in=event_ids)
            | Q(
                start_date__lte=end_date + timedelta(days=2),
                end_date__gte=start_date - timedelta(days=2),
            ),
            course__in=courses,
            published_at__isnull=False,
        )
        .prefetch_related("slots")
        .order_by("course__start_date", "course_id", "start_date", "pk")
    )


def get_report_data(
    pet, start_date, end_date, course=None, *, user=None, with_filters=False, report_zone=None
):
    """SQLite BEGIN IMMEDIATE protects these reads. Release it before any calculations."""
    zone = ZoneInfo(report_zone) if report_zone else timezone.get_current_timezone()
    stop = end_date + timedelta(days=1)
    intervals = civil_intervals(start_date, stop, zone)
    with transaction.atomic():
        as_of = timezone.now()
        pets = (
            Pet.objects.visible(user)
            if user is not None
            else Pet.objects.filter(owner_id=pet.owner_id)
        )
        pet = pets.get(pk=pet.pk)
        animals = list(pets.only("name")) if with_filters else []
        active = pet.courses.filter(deleted_at=None)
        selected = active.filter(pk=course.pk) if course is not None else active
        by_course = {c.pk: c for c in (active if with_filters else selected)}
        if course is not None:
            if course.pk not in by_course:
                raise Course.DoesNotExist
            course = by_course[course.pk]

        # Select saved instants first. Even a change to historical IANA rules
        # must not hide an intake that appears in the calendar.
        rows = list(
            Intake.objects.calendar()
            .filter(
                civil_dates(start_date, stop, zone),
                prescription__course__in=selected,
            )
            .select_related("marked_by")
        )
        event_ids = {row.prescription_id for row in rows}
        prescriptions = published_prescriptions(selected, start_date, end_date, event_ids)
        by_rx = {}
        for rx in prescriptions:
            rx.course = by_course[rx.course_id]
            source = rx.course.zone
            if rx.pk in event_ids or (
                any(
                    a < end and b > begin
                    for a, b in intervals
                    for begin, end in civil_intervals(
                        rx.start_date, rx.end_date + timedelta(days=1), source
                    )
                )
            ):
                by_rx[rx.pk] = rx
        notes = list(
            pet.observations.filter(civil_dates(start_date, stop, zone, "observed_at"))
            .select_related("author")
            .order_by("observed_at", "pk")
        )

    # Reuse the same objects (including prefetched slots) throughout the report.
    for row in rows:
        row.prescription = by_rx[row.prescription_id]
    return ReportData(
        pet=pet,
        animals=animals,
        report_zone=str(zone),
        course=course,
        courses=list(by_course.values()),
        prescriptions=list(by_rx.values()),
        rows=rows,
        notes=notes,
        start=start_date,
        end=end_date,
        as_of=as_of,
    )


def calculate_adherence(daily):
    counts = {key: sum(day[key] for day in daily) for key in ("taken", "skipped", "due")}
    if invalid := sum(day.get("invalid", 0) for day in daily):
        counts["invalid"] = invalid
    total = sum(counts.values())
    percent = round(100 * counts["taken"] / total, 1) if total else None
    return {"counts": counts, "total": total, "percent": percent}


def medicine_progress(rows, *, as_of, whole_day=False, problems=None):
    """Include future slots in the denominator only for the full day plan."""
    groups = {}
    excluded = []
    for row in rows:
        if not row.in_plan or row.prescription.course.pet.before_birth(row.planned_at):
            excluded.append(row.prescription)
            continue
        rx = row.prescription
        name = " ".join(rx.medicine_name.split())
        # A manual name cannot establish identity, even within the same course.
        key = (rx.course.pet_id, rx.medication_id, None if rx.medication_id else rx.pk)
        group = groups.setdefault(
            key,
            {
                "name": name,
                "pet": rx.course.pet,
                "taken": 0,
                "skipped": 0,
                "due": 0,
                "upcoming": 0,
                "invalid": 0,
                "prescription_ids": set(),
            },
        )
        group["prescription_ids"].add(rx.pk)
        if not whole_day and not row.counts_at(as_of):
            continue
        problem = problems.get(row.pk) if problems is not None else recorded_time_error(row, as_of)
        if problem:
            group["invalid"] += 1
        else:
            group[row.state_at(as_of)] += 1
    for rx in excluded:
        if rx.medication_id and (group := groups.get((rx.course.pet_id, rx.medication_id, None))):
            group["prescription_ids"].add(rx.pk)
    names = Counter((g["pet"].pk, g["name"].casefold()) for g in groups.values())
    for (pet_id, medication_id, rx_id), group in groups.items():
        group["suffix"] = ""
        if names[pet_id, group["name"].casefold()] > 1:
            source = f"каталог №{medication_id}" if medication_id else f"назначение №{rx_id}"
            group["suffix"] = f" · {source}"
            group["name"] += group["suffix"]
        total = sum(group[key] for key in ("taken", "skipped", "due", "upcoming", "invalid"))
        group["total"] = total
        group["percent"] = round(100 * group["taken"] / total, 1) if total else None
    return list(groups.values())


def calculate_delays(deviations):
    delays = [delta.total_seconds() / 60 for delta in deviations if delta > timedelta(0)]
    return round(median(delays), 1) if delays else None


def calculate_weight_change(notes):
    weights = [n.weight_kg for n in notes if n.weight_kg is not None]
    return weights[-1] - weights[0] if len(weights) > 1 else None


def build_timeline(rows, notes, *, as_of=None, problems=None):
    as_of = as_of or timezone.now()
    problems = problems or {}
    timeline = defaultdict(list)
    for row in rows:
        day = timezone.localdate(row.planned_at)
        problem = problems.get(row.pk)
        state = "invalid" if problem else row.state_at(as_of)
        timeline[day].append(
            {
                "at": row.planned_at,
                "row": row,
                "state": state,
                "label": INVALID_LABEL if problem else STATUS_LABELS[state],
                "problem": problem,
                "delay": round((row.actual_at - row.planned_at).total_seconds() / 60, 1)
                if row.actual_at and not problem
                else None,
            }
        )
    for note in notes:
        timeline[timezone.localdate(note.observed_at)].append(
            {"at": note.observed_at, "note": note}
        )
    return [(day, sorted(items, key=lambda e: e["at"])) for day, items in sorted(timeline.items())]


def build_charts(daily, notes):
    charts = weight_chart(notes)
    if daily:
        keys = ["taken", "skipped", "due"]
        if any(day["invalid"] for day in daily):
            keys.append("invalid")
        charts["statuses"] = [
            {
                "type": "bar",
                "uid": key,
                "name": STATUS_LABELS.get(key, INVALID_LABEL),
                "x": [day["day"].isoformat() for day in daily],
                "y": [day[key] for day in daily],
                "hovertemplate": "%{x|%d.%m} · %{y}<extra>%{fullData.name}</extra>",
            }
            for key in keys
        ]
    return charts


def build_report(pet, start_date, end_date, course=None, *, report_zone=None):
    return summarize(get_report_data(pet, start_date, end_date, course, report_zone=report_zone))


def summarize(data):
    with timezone.override(data.report_zone):
        return _summarize(data)


def _summarize(data):
    elapsed = [
        row
        for row in data.rows
        if row.counts_at(data.as_of) and not data.pet.before_birth(row.planned_at)
    ]
    problems = time_problems(data.rows, data.as_of)
    warnings = []
    if any(data.pet.before_birth(row.planned_at) for row in data.rows):
        warnings.append(
            "Приёмы, запланированные раньше даты рождения, исключены из статистики. Проверьте даты."
        )
    if invalid_marks := sum(
        not data.pet.before_birth(row.planned_at) and row.pk in problems for row in data.rows
    ):
        warnings.append(
            f"Проверьте фактическое время. Противоречивых отметок — {invalid_marks}. "
            "Они не засчитаны как выполненные и не участвуют в расчёте задержек. "
            "Наступившие приёмы остаются в общем числе."
        )
    if any(data.pet.before_birth(note.observed_at) for note in data.notes):
        warnings.append(
            "В дневнике есть наблюдения раньше даты рождения питомца. Проверьте даты записей и дату рождения по времени Екатеринбурга."
        )
    daily = count_by_day(elapsed, problems)
    missed = {row.prescription.course_id for row in elapsed if row.status == Intake.Status.SKIPPED}
    deviations = (
        row.actual_at - row.planned_at
        for row in elapsed
        if row.status == Intake.Status.TAKEN and row.pk not in problems
    )
    course_ids = {rx.course_id for rx in data.prescriptions}
    intervals = civil_intervals(
        data.start, data.end + timedelta(days=1), ZoneInfo(data.report_zone)
    )
    return {
        "pet": data.pet,
        "report_zone": data.report_zone,
        "pet_age": data.pet.age_on(timezone.localdate(data.as_of, BIRTH_ZONE)),
        "as_of": data.as_of,
        "start": data.start,
        "end": data.end,
        "course": data.course,
        "report_courses": [data.course]
        if data.course
        else [
            c
            for c in data.courses
            if c.pk in course_ids
            or any(
                a < end and b > begin
                for a, b in intervals
                for begin, end in civil_intervals(
                    c.start_date, c.end_date + timedelta(days=1), c.zone
                )
            )
        ],
        **calculate_adherence(daily),
        "time_warning": " ".join(warnings),
        "by_medicine": medicine_progress(data.rows, as_of=data.as_of, problems=problems),
        "delay": calculate_delays(deviations),
        "delta": calculate_weight_change(data.notes),
        "notes": data.notes,
        "daily": daily,
        "timeline": build_timeline(data.rows, data.notes, as_of=data.as_of, problems=problems),
        "charts": build_charts(daily, data.notes),
        "prescriptions": data.prescriptions,
        "missed_courses": [c for c in data.courses if c.pk in missed],
    }
