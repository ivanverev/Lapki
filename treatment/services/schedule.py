import json
from collections import defaultdict
from datetime import datetime, time, timedelta
from hashlib import sha256

from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone

from pets.models import Pet

from ..models import Intake, IntakeCorrection, Prescription


def midnight(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def events(start, end, slots):
    by_day = defaultdict(list)
    for day, hour in sorted(slots):
        by_day[day].append(hour)
    if not by_day:
        return
    for i in range((end - start).days + 1):
        date = start + timedelta(days=i)
        for hour in by_day[date.weekday()]:
            at = timezone.make_aware(datetime.combine(date, hour))
            # At a clock change this wall time can occur twice or not at all.
            if at.utcoffset() != at.replace(fold=1).utcoffset():
                raise ValidationError(
                    f"Из-за перевода часов время {at:%d.%m.%Y %H:%M} пропущено или "
                    "повторяется. Выберите другое время в черновике."
                )
            yield at


def slot_pairs(rx):
    return [(slot.weekday, slot.local_time) for slot in rx.slots.all()]


def preview_version(rx):
    """Identify the exact prescription and times shown to the owner."""
    data = (
        rx.pk,
        rx.course_id,
        rx.medication_id,
        rx.medicine_name,
        rx.dose_text,
        rx.directions,
        rx.start_date,
        rx.end_date,
        slot_pairs(rx),
    )
    return sha256(json.dumps(data, cls=DjangoJSONEncoder).encode()).hexdigest()


def summary(rx):
    start = rx.start_date
    days = (rx.end_date - start).days
    weekday = start.weekday()
    count = 0
    first = last = None
    for day, hour in slot_pairs(rx):
        offset = (day - weekday) % 7
        if offset > days:
            continue
        repeats = (days - offset) // 7
        count += repeats + 1
        first_at = datetime.combine(start + timedelta(days=offset), hour)
        last_at = datetime.combine(start + timedelta(days=offset + 7 * repeats), hour)
        if first is None or first_at < first:
            first = first_at
        if last is None or last_at > last:
            last = last_at
    return {
        "count": count,
        "first": timezone.make_aware(first) if first is not None else None,
        "last": timezone.make_aware(last) if last is not None else None,
    }


@transaction.atomic
def publish(pk, *, expected_version=None):
    rx = (
        Prescription.objects.select_for_update()
        .select_related("course")
        .prefetch_related("slots")
        .get(pk=pk, course__deleted_at=None)
    )
    if rx.published_at:
        return
    if expected_version is not None and expected_version != preview_version(rx):
        raise ValidationError("График не опубликован. Проверьте назначение ещё раз и подтвердите.")
    if not rx.course.start_date <= rx.start_date <= rx.end_date <= rx.course.end_date:
        raise ValidationError("Проверьте даты курса и назначения.")
    pending = []
    generated = False
    for at in events(rx.start_date, rx.end_date, slot_pairs(rx)):
        generated = True
        pending.append(Intake(prescription=rx, planned_at=at))
        if len(pending) == 500:
            Intake.objects.bulk_create(pending)
            pending.clear()
    if pending:
        Intake.objects.bulk_create(pending)
    if not generated:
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


def validate_mark(status, actual_at, now):
    if (
        status not in ("taken", "skipped")
        or (status == "taken") != (actual_at is not None)
        or (actual_at and actual_at > now)
    ):
        raise ValidationError("Проверьте результат и фактическое время.")


@transaction.atomic
def mark(pk, user, status, actual_at=None):
    now = timezone.now()
    validate_mark(status, actual_at, now)
    pet_id = (
        Intake.objects.filter(pk=pk).values_list("prescription__course__pet_id", flat=True).first()
    )
    if pet_id is None or not Pet.objects.select_for_update().filter(pk=pet_id).first():
        return 0
    return Intake.objects.filter(
        pk=pk,
        prescription__course__pet__in=Pet.objects.visible(user),
        prescription__course__deleted_at=None,
        status="planned",
        planned_at__lte=now,
    ).update(status=status, actual_at=actual_at, marked_by=user, marked_at=now)


@transaction.atomic
def correct_mark(pk, user, *, revision, reason, status, actual_at=None):
    """Return False if this version of the mark is no longer editable."""
    row = (
        Intake.objects.select_for_update()
        .select_related("prescription__course__pet")
        .filter(pk=pk)
        .first()
    )
    if not row or not row.can_correct(user) or row.revision != revision:
        return False
    now = timezone.now()
    validate_mark(status, actual_at, now)
    reason = reason.strip()
    if not reason:
        raise ValidationError("Укажите причину исправления.")
    # Telegram keeps seconds, while the website displays and accepts whole minutes.
    if row.status == status and (
        not actual_at
        or row.actual_at.replace(second=0, microsecond=0)
        == actual_at.replace(second=0, microsecond=0)
    ):
        raise ValidationError("Измените результат или фактическое время приёма.")

    IntakeCorrection.objects.create(
        intake=row,
        previous_status=row.status,
        previous_actual_at=row.actual_at,
        previous_marked_by_id=row.marked_by_id,
        previous_marked_at=row.marked_at,
        status=status,
        actual_at=actual_at,
        changed_by=user,
        changed_at=now,
        reason=reason,
    )
    row.status = status
    row.actual_at = actual_at
    row.marked_by = user
    row.marked_at = now
    row.revision += 1
    row.save(update_fields=["status", "actual_at", "marked_by", "marked_at", "revision"])
    return True
