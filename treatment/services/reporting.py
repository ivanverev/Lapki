from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median

from django.db.models import Count, Exists, F, OuterRef, Q, QuerySet
from django.db.models.functions import TruncDate
from django.utils import timezone

from pets.charts import weight_chart
from pets.models import Observation

from ..models import STATUS_LABELS, Course, Intake, Prescription
from .schedule import midnight


@dataclass
class ReportData:
    prescriptions: QuerySet[Prescription]
    missed_courses: QuerySet[Course]
    rows: list[Intake]
    notes: list[Observation]
    daily: list[dict]
    deviations: list[timedelta]
    as_of: datetime


def count_by_day(elapsed):
    """Общие данные для сводки и графика по местным датам."""
    return list(
        elapsed.annotate(day=TruncDate("planned_at"))
        .values("day")
        .annotate(
            taken=Count("pk", filter=Q(status="taken")),
            skipped=Count("pk", filter=Q(status="skipped")),
            due=Count("pk", filter=Q(status="planned")),
        )
        .order_by("day")
    )


def published_prescriptions(courses, start_date, end_date):
    return (
        Prescription.objects.filter(
            course__in=courses,
            published_at__isnull=False,
            start_date__lte=end_date,
            end_date__gte=start_date,
        )
        .select_related("course")
        .prefetch_related("slots")
        .order_by("course__start_date", "course_id", "start_date", "pk")
    )


def get_report_data(pet, start_date, end_date, course=None):
    start, stop = midnight(start_date), midnight(end_date + timedelta(days=1))
    courses = pet.courses.filter(deleted_at=None)
    if course:
        courses = courses.filter(pk=course.pk)
    prescriptions = published_prescriptions(courses, start_date, end_date)
    rows = Intake.objects.filter(
        prescription__in=prescriptions, planned_at__gte=start, planned_at__lt=stop
    ).select_related("prescription__course__pet", "marked_by")
    notes = list(
        pet.observations.filter(observed_at__gte=start, observed_at__lt=stop)
        .select_related("author")
        .order_by("observed_at", "pk")
    )
    now = timezone.now()
    elapsed = rows.filter(planned_at__lte=now).exclude(status="cancelled")
    missed = elapsed.filter(status="skipped", prescription__course_id=OuterRef("pk"))
    deviations = elapsed.filter(status="taken").values_list(
        F("actual_at") - F("planned_at"), flat=True
    )
    return ReportData(
        prescriptions=prescriptions,
        missed_courses=courses.filter(Exists(missed)),
        rows=list(rows),
        notes=notes,
        daily=count_by_day(elapsed),
        deviations=list(deviations),
        as_of=now,
    )


def calculate_adherence(daily):
    counts = {key: sum(day[key] for day in daily) for key in ("taken", "skipped", "due")}
    total = sum(counts.values())
    percent = round(100 * counts["taken"] / total, 1) if total else None
    return {"counts": counts, "total": total, "percent": percent}


def medicine_progress(rows, *, as_of=None):
    """Report through as_of, or the entire day's plan when no cutoff is given."""
    groups = {}
    for row in rows:
        if row.status == Intake.Status.CANCELLED:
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
                "prescription_ids": set(),
            },
        )
        group["prescription_ids"].add(rx.pk)
        if as_of and row.planned_at > as_of:
            continue
        if row.status == Intake.Status.PLANNED:
            group["due" if as_of else row.state] += 1
        else:
            group[row.status] += 1
    names = Counter((g["pet"].pk, g["name"].casefold()) for g in groups.values())
    for (pet_id, medication_id, rx_id), group in groups.items():
        group["suffix"] = ""
        if names[pet_id, group["name"].casefold()] > 1:
            source = f"каталог №{medication_id}" if medication_id else f"назначение №{rx_id}"
            group["suffix"] = f" · {source}"
            group["name"] += group["suffix"]
        total = sum(group[key] for key in ("taken", "skipped", "due", "upcoming"))
        group["total"] = total
        group["percent"] = round(100 * group["taken"] / total, 1) if total else None
    return list(groups.values())


def calculate_delays(deviations):
    delays = [delta.total_seconds() / 60 for delta in deviations if delta > timedelta(0)]
    return round(median(delays), 1) if delays else None


def calculate_weight_change(notes):
    weights = [n.weight_kg for n in notes if n.weight_kg is not None]
    return weights[-1] - weights[0] if len(weights) > 1 else None


def build_timeline(rows, notes):
    timeline = defaultdict(list)
    for row in rows:
        day = timezone.localdate(row.planned_at)
        timeline[day].append(
            {
                "at": row.planned_at,
                "row": row,
                "delay": round((row.actual_at - row.planned_at).total_seconds() / 60, 1)
                if row.actual_at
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
        charts["statuses"] = [
            {
                "type": "bar",
                "uid": key,
                "name": STATUS_LABELS[key],
                "x": [day["day"].isoformat() for day in daily],
                "y": [day[key] for day in daily],
                "hovertemplate": "%{x|%d.%m} · %{y}<extra>%{fullData.name}</extra>",
            }
            for key in ("taken", "skipped", "due")
        ]
    return charts


def build_report(pet, start_date, end_date, course=None):
    data = get_report_data(pet, start_date, end_date, course)
    return {
        "start": start_date,
        "end": end_date,
        "course": course,
        **calculate_adherence(data.daily),
        "by_medicine": medicine_progress(data.rows, as_of=data.as_of),
        "delay": calculate_delays(data.deviations),
        "delta": calculate_weight_change(data.notes),
        "notes": data.notes,
        "daily": data.daily,
        "timeline": build_timeline(data.rows, data.notes),
        "charts": build_charts(data.daily, data.notes),
        "prescriptions": data.prescriptions,
        "missed_courses": data.missed_courses,
    }
