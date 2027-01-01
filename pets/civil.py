"""Select civil dates even when the previous day resumes after midnight."""

from datetime import UTC, datetime, time, timedelta

from django.utils import timezone

from .zones import midnight


def day_boundary(day, zone):
    """First midnight and the optional interval that falls back into yesterday."""
    first = midnight(day, zone).astimezone(UTC)
    second = datetime.combine(day, time.min, zone).replace(fold=1).astimezone(UTC)
    if second <= first or (second - timedelta(microseconds=1)).astimezone(zone).date() >= day:
        return first, None
    low, high = first, second - timedelta(seconds=1)
    while high - low > timedelta(seconds=1):
        middle = low + timedelta(seconds=(high - low).seconds // 2)
        if middle.astimezone(zone).date() < day:
            high = middle
        else:
            low = middle
    return first, (high, second)


def civil_intervals(start, stop, zone=None):
    """Disjoint UTC intervals for the local dates [start, stop)."""
    zone = zone or timezone.get_current_timezone()
    first, hole = day_boundary(start, zone)
    last, tail = day_boundary(stop, zone)
    if first >= last:
        return []
    parts = [(first, hole[0]), (hole[1], last)] if hole else [(first, last)]
    if tail:
        parts.append(tail)
    return [(a, b) for a, b in parts if a < b]


def civil_dates(start, stop, zone=None, field="planned_at"):
    from django.db.models import Q

    query = Q(pk__in=[])
    for a, b in civil_intervals(start, stop, zone):
        query |= Q(**{field + "__gte": a, field + "__lt": b})
    return query
