from collections import defaultdict
from datetime import datetime, time, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from ..models import Intake, Prescription


def midnight(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def events(start, end, slots):
    by_day = defaultdict(list)
    for day, hour in sorted(slots):
        by_day[day].append(hour)
    for i in range((end - start).days + 1):
        date = start + timedelta(days=i)
        for hour in by_day[date.weekday()]:
            yield timezone.make_aware(datetime.combine(date, hour))


def slot_pairs(rx):
    return list(rx.slots.values_list("weekday", "local_time"))


def summary(rx):
    count = 0
    first = last = None
    for at in events(rx.start_date, rx.end_date, slot_pairs(rx)):
        count += 1
        first = first or at
        last = at
    return {"count": count, "first": first, "last": last}


@transaction.atomic
def publish(pk):
    rx = Prescription.objects.select_for_update().select_related("course").get(pk=pk)
    if rx.published_at:
        return
    if not rx.course.start_date <= rx.start_date <= rx.end_date <= rx.course.end_date:
        raise ValidationError("Проверьте даты курса и назначения.")
    pending = []
    for at in events(rx.start_date, rx.end_date, slot_pairs(rx)):
        pending.append(Intake(prescription=rx, planned_at=at))
        if len(pending) == 500:
            Intake.objects.bulk_create(pending)
            pending.clear()
    if pending:
        Intake.objects.bulk_create(pending)
    if not rx.intakes.exists():
        raise ValidationError("В выбранные даты нет приёмов.")
    rx.published_at = timezone.now()
    rx.save(update_fields=["published_at"])


@transaction.atomic
def close(pk):
    rx = Prescription.objects.select_for_update().get(pk=pk)
    if not rx.published_at or rx.closed_at:
        return
    rx.closed_at = timezone.now()
    rx.save(update_fields=["closed_at"])
    rx.intakes.filter(status="planned", planned_at__gt=rx.closed_at).update(status="cancelled")


def mark(pk, user, status, actual_at=None):
    now = timezone.now()
    if (
        status not in ("taken", "skipped")
        or (status == "taken") != (actual_at is not None)
        or (actual_at and actual_at > now)
    ):
        raise ValidationError("Проверьте результат и фактическое время.")
    return Intake.objects.filter(pk=pk, status="planned", planned_at__lte=now).update(
        status=status, actual_at=actual_at, marked_by=user, marked_at=now
    )
