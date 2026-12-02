from collections import defaultdict
from datetime import timedelta
from statistics import median

from django.db.models import Count, Exists, F, OuterRef, Q
from django.utils import timezone

from pets.charts import weight_chart

from ..models import STATUS_LABELS, Intake, Prescription
from .schedule import midnight


def build_report(pet, start_date, end_date, course=None):
    now = timezone.now()
    start, stop = midnight(start_date), midnight(end_date + timedelta(days=1))
    courses = pet.courses.all()
    if course:
        courses = courses.filter(pk=course.pk)
    prescriptions = (
        Prescription.objects.filter(
            course__in=courses,
            published_at__isnull=False,
            start_date__lte=end_date,
            end_date__gte=start_date,
        )
        .select_related("course")
        .prefetch_related("slots")
    )
    rows = Intake.objects.filter(
        prescription__in=prescriptions, planned_at__gte=start, planned_at__lt=stop
    ).select_related("prescription", "marked_by")
    notes = list(
        pet.observations.filter(observed_at__gte=start, observed_at__lt=stop)
        .select_related("author")
        .order_by("observed_at", "pk")
    )
    elapsed = rows.filter(planned_at__lte=now).exclude(status="cancelled")
    counts = elapsed.aggregate(
        taken=Count("pk", filter=Q(status="taken")),
        skipped=Count("pk", filter=Q(status="skipped")),
        due=Count("pk", filter=Q(status="planned")),
    )
    total = sum(counts.values())
    delays = [
        (actual - plan).total_seconds() / 60
        for actual, plan in elapsed.filter(
            status="taken", actual_at__gt=F("planned_at")
        ).values_list("actual_at", "planned_at")
    ]
    weights = [n.weight_kg for n in notes if n.weight_kg is not None]
    timeline = defaultdict(list)
    daily = defaultdict(lambda: dict.fromkeys(counts, 0))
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
        if row.planned_at <= now and row.status != "cancelled":
            daily[day]["due" if row.status == "planned" else row.status] += 1
    for note in notes:
        timeline[timezone.localdate(note.observed_at)].append(
            {"at": note.observed_at, "note": note}
        )
    grouped = [
        (day, sorted(items, key=lambda e: e["at"])) for day, items in sorted(timeline.items())
    ]
    charts = weight_chart(notes)
    if daily:
        charts["statuses"] = [
            {
                "type": "bar",
                "name": STATUS_LABELS[key],
                "x": [d.isoformat() for d in daily],
                "y": [v[key] for v in daily.values()],
                "marker": {"color": color},
                "hovertemplate": "%{x|%d.%m} · %{y}<extra>%{fullData.name}</extra>",
            }
            for key, color in [("taken", "#278474"), ("skipped", "#c05e4a"), ("due", "#eab24d")]
        ]
    missed = elapsed.filter(status="skipped", prescription__course_id=OuterRef("pk"))
    return {
        "start": start_date,
        "end": end_date,
        "course": course,
        "counts": counts,
        "total": total,
        "percent": round(100 * counts["taken"] / total, 1) if total else None,
        "delay": round(median(delays), 1) if delays else None,
        "delta": weights[-1] - weights[0] if len(weights) > 1 else None,
        "timeline": grouped,
        "charts": charts,
        "prescriptions": prescriptions,
        "missed_courses": courses.filter(Exists(missed)),
    }
