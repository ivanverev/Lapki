from calendar import monthrange
from datetime import date, timedelta
from urllib.parse import urlencode

from django.utils import timezone

from pets.models import Pet
from pets.queries import visible_pets

from ..models import Intake
from .reporting import medicine_progress, time_problems
from .schedule import midnight, recorded_time_error

MIN_DATE = date(2, 1, 1)
MAX_DATE = date(9998, 12, 31)


def request_time(request):
    """Keep the page and its navigation badge on the same side of midnight."""
    if not hasattr(request, "intake_as_of"):
        request.intake_as_of = timezone.now()
    return request.intake_as_of


def accessible(user):
    return (
        Intake.objects.calendar()
        .filter(prescription__course__pet__in=Pet.objects.visible(user))
        .select_related("prescription__course__pet", "marked_by")
    )


def daily_summary(user, as_of):
    day = timezone.localdate(as_of)
    rows = list(
        accessible(user).filter(
            planned_at__gte=midnight(day), planned_at__lt=midnight(day + timedelta(days=1))
        )
    )
    plan = [r for r in rows if r.in_plan]
    elapsed = [r for r in plan if r.counts_at(as_of)]
    due = [r for r in elapsed if r.can_mark_at(as_of)]
    problems = time_problems(rows, as_of)
    for row in rows:
        row.time_problem = problems.get(row.pk)
    taken = sum(r.status == Intake.Status.TAKEN and r.pk not in problems for r in elapsed)
    total = len(plan)
    animals = list(visible_pets(user))
    return {
        "day": day,
        "by_medicine": medicine_progress(plan, as_of=as_of, whole_day=True, problems=problems),
        "rows": rows,
        "animals": animals,
        "pet_count": len(animals),
        "first_due": due[0] if due else None,
        "due": len(due),
        "due_count": sum(r.open_due_at(as_of) for r in due),
        "elapsed": len(elapsed),
        "taken": taken,
        "total": total,
        "progress": round(100 * taken / total) if total else 0,
    }


def calendar_data(user, filters, params, as_of):
    week = filters["mode"] == "week"
    start = filters["date"] - timedelta(days=filters["date"].weekday() if week else 0)
    span = timedelta(days=7 if week else 1)
    month = filters["mode"] == "month"
    today_date = timezone.localdate(as_of)
    focus = filters["date"]
    if month:
        start = focus.replace(day=1)
        span = timedelta(days=monthrange(start.year, start.month)[1])
    first = start - timedelta(days=start.weekday()) if month else start
    stop = start + span
    if month:
        stop += timedelta(days=(-stop.weekday()) % 7)
    rows = accessible(user).filter(planned_at__gte=midnight(first), planned_at__lt=midnight(stop))
    if filters["pet"]:
        rows = rows.filter(prescription__course__pet=filters["pet"])
    if filters["course"]:
        rows = rows.filter(prescription__course=filters["course"])
    if filters["status"] == "due":
        rows = rows.due(as_of)
    elif filters["status"] == "upcoming":
        rows = rows.upcoming(as_of)
    elif filters["status"] == "cancelled":
        rows = rows.cancelled()
    elif filters["status"]:
        rows = rows.filter(status=filters["status"])
    days = {start + timedelta(days=i): [] for i in range(span.days)}
    grid = {first + timedelta(days=i): [] for i in range((stop - first).days)} if month else days
    for row in rows:
        row.time_problem = recorded_time_error(row, as_of)
        grid[timezone.localdate(row.planned_at)].append(row)

    def link(**changes):
        if "date" in changes and not MIN_DATE <= changes["date"] <= MAX_DATE:
            return None
        return "?" + urlencode({**params, **changes})

    previous = (start - timedelta(days=1)).replace(day=1) if month else start - span
    # The first supported week may start in the previous year.
    if week and previous < MIN_DATE < start:
        previous = MIN_DATE

    return {
        "month": month,
        "month_url": link(mode="month"),
        "this_week": link(mode="week", date=today_date),
        "cells": [(day, link(mode="day", date=day), items) for day, items in grid.items()]
        if month
        else [],
        "weeks": len(grid) // 7,
        "week": week,
        "start": start,
        "end": start + span - timedelta(days=1),
        "days": days,
        "prev": link(date=previous),
        "following": link(date=start + span),
        "current": link(date=today_date),
        "day_url": link(mode="day"),
        "week_url": link(mode="week", date=focus),
        "now": today_date,
    }
