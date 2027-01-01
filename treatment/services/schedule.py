import json
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import batched, islice
from unicodedata import normalize

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import OperationalError, transaction
from django.db.models import Q
from django.utils import timezone

from medications.models import folded
from pets.civil import civil_intervals
from pets.models import Pet
from pets.zones import (
    BIRTH_ZONE,
    midnight,  # noqa: F401 - public schedule helper
    wall_time,
    zone_name,
)

from ..models import Intake, IntakeCorrection, Prescription


def source_zone(rx):
    return rx.course.zone if rx.course_id else timezone.get_default_timezone()


def events(start, end, slots, zone=None):
    by_day = defaultdict(list)
    for day, hour in sorted(slots):
        by_day[day].append(hour)
    if not by_day:
        return
    for i in range((end - start).days + 1):
        date = start + timedelta(days=i)
        for hour in by_day[date.weekday()]:
            yield wall_time(date, hour, zone)


def hourly_range(rx, hour):
    # Keep elapsed hours constant across midnight and historical offset changes.
    first = wall_time(rx.start_date, hour, source_zone(rx)).astimezone(UTC)
    step = timedelta(hours=rx.interval)
    for begin, stop in civil_intervals(
        rx.start_date, rx.end_date + timedelta(days=1), source_zone(rx)
    ):
        start = max(0, -((first - begin) // step))
        end = -((first - stop) // step)
        if end > start:
            yield first + start * step, step, end - start


def cycle_lengths(rx):
    match rx.schedule:
        case Prescription.Schedule.ALTERNATE:
            return 1, 2
        case Prescription.Schedule.DAYS:
            return 1, rx.interval
        case Prescription.Schedule.CYCLE:
            return rx.active_days, rx.active_days + rx.break_days
        case Prescription.Schedule.ONCE:
            return 1, (rx.end_date - rx.start_date).days + 1
        case _:
            return 1, 1


def planned_events(rx, pairs):
    if rx.schedule in (Prescription.Schedule.WEEKLY, Prescription.Schedule.SPLIT):
        yield from events(rx.start_date, rx.end_date, pairs, source_zone(rx))
        return
    hours = sorted({t for _, t in pairs})
    if not hours:
        return
    if rx.schedule == Prescription.Schedule.HOURS:
        for first, step, count in hourly_range(rx, hours[0]):
            for i in range(count):
                yield timezone.localtime(first + step * i, source_zone(rx))
        return
    active, cycle = cycle_lengths(rx)
    length = (rx.end_date - rx.start_date).days + 1
    for start in range(0, length, cycle):
        for offset in range(start, min(start + active, length)):
            for hour in hours:
                yield wall_time(rx.start_date + timedelta(days=offset), hour, source_zone(rx))


def slot_pairs(rx):
    return [(slot.weekday, slot.local_time) for slot in rx.slots.all()]


def course_data(course):
    return (
        course.pk,
        course.title,
        course.schedule_zone,
        course.start_date,
        course.end_date,
        course.pet_id,
        course.pet.owner_id,
    )


def course_version(course, limits):
    data = (*course_data(course), limits)
    return signing.Signer(salt="treatment.course.edit").signature(
        json.dumps(data, cls=DjangoJSONEncoder, sort_keys=True)
    )


def deletion_prescriptions():
    from django.db.models import Count, Max, Sum

    return (
        Prescription.objects.annotate(
            history_count=Count(
                "intakes",
                filter=Q(intakes__status__in=["taken", "skipped"]) | Q(intakes__revision__gt=0),
            ),
            event_count=Count("intakes"),
            last_event=Max("intakes__pk"),
            revisions=Sum("intakes__revision"),
            last_mark=Max("intakes__marked_at"),
        )
        .prefetch_related("slots")
        .order_by("start_date", "pk")
    )


def deletion_version(course, prescriptions=None):
    if prescriptions is None:
        prescriptions = deletion_prescriptions().filter(course=course)
    state = []
    for rx in prescriptions:
        rx.course = course
        state.append(
            (
                preview_version(rx),
                rx.closed_at,
                rx.history_count,
                rx.event_count,
                rx.last_event,
                rx.revisions,
                rx.last_mark,
            )
        )
    return course_version(course, ["delete", state])


def preview_version(rx):
    """Identify the exact prescription and times shown to the owner."""
    data = (
        rx.pk,
        *course_data(rx.course),
        rx.published_at.isoformat() if rx.published_at else None,
        rx.medication_id,
        rx.release_snapshot,
        rx.medicine_name,
        rx.dose_text,
        rx.directions,
        rx.start_date,
        rx.end_date,
        rx.schedule,
        rx.interval,
        rx.active_days,
        rx.break_days,
        [(s.pk, s.weekday, s.local_time.isoformat()) for s in rx.slots.all()],
    )
    return sha256(json.dumps(data, cls=DjangoJSONEncoder).encode()).hexdigest()


def summary(rx, pairs=None):
    """Count saved or submitted times without generating individual intakes."""
    if pairs is None:
        pairs = slot_pairs(rx)
    start = rx.start_date
    days = (rx.end_date - start).days
    if rx.schedule not in (Prescription.Schedule.WEEKLY, Prescription.Schedule.SPLIT):
        hours = sorted({t for _, t in pairs})
        if not hours:
            return {"count": 0, "first": None, "last": None}
        if rx.schedule == Prescription.Schedule.HOURS:
            ranges = list(hourly_range(rx, hours[0]))
            first, step, count = ranges[-1]
            return {
                "count": sum(part[2] for part in ranges),
                "first": timezone.localtime(ranges[0][0], source_zone(rx)),
                "last": timezone.localtime(first + (count - 1) * step, source_zone(rx)),
            }
        active, cycle = cycle_lengths(rx)
        cycles, remainder = divmod(days, cycle)
        last_day = start + timedelta(days=cycles * cycle + min(remainder, active - 1))
        return {
            "count": (cycles * active + min(remainder + 1, active)) * len(hours),
            "first": wall_time(start, hours[0], source_zone(rx)),
            "last": wall_time(last_day, hours[-1], source_zone(rx)),
        }
    weekday = start.weekday()
    count = 0
    first = last = None
    for day, hour in pairs:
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
        "first": wall_time(first.date(), first.time(), source_zone(rx))
        if first is not None
        else None,
        "last": wall_time(last.date(), last.time(), source_zone(rx)) if last is not None else None,
    }


def publication_error(count):
    if count <= 0:
        return "В выбранные даты нет приёмов."
    limit = settings.MAX_INTAKES_PER_PRESCRIPTION
    if count > limit:
        return (
            f"Приёмов по графику — {count}. Максимум на одно назначение — {limit}. "
            "Проверьте дату окончания или разделите график на несколько назначений. "
            "Последний день входит в график. Следующее назначение начните после него, "
            "сохранив интервал между приёмами и дни перерыва."
        )
    return None


@dataclass(frozen=True)
class Overlap:
    other: Prescription
    possible: bool
    first: datetime
    last: datetime
    count: int
    token: str


@dataclass(frozen=True)
class Publication:
    times: list[datetime]
    overlaps: list[Overlap]
    version: str


def normalized_name(name):
    return folded(" ".join(normalize("NFKC", name).split()))


def find_overlaps(rx, times, version):
    rows = Intake.objects.filter(
        prescription__course__pet_id=rx.course.pet_id,
        prescription__course__deleted_at=None,
        prescription__published_at__isnull=False,
        prescription__closed_at=None,
        status=Intake.Status.PLANNED,
    )
    if rx.medication_id:
        rows = rows.filter(
            Q(prescription__medication_id=rx.medication_id) | Q(prescription__medication=None)
        )

    # Keep SQLite parameter lists small. Compare actual instants, including hourly
    # schedules across midnight, without loading every intake in the date range.
    matches = defaultdict(list)
    for batch in batched(times, 500):
        events = rows.filter(planned_at__in=batch).values_list(
            "prescription_id", "pk", "planned_at", "revision"
        )
        for other_id, pk, at, revision in events:
            matches[other_id].append((pk, at, revision))

    others = (
        Prescription.objects.filter(pk__in=matches)
        .select_related("course__pet")
        .prefetch_related("slots")
        .order_by("pk")
    )
    name = normalized_name(rx.medicine_name)
    signer = signing.Signer(salt="treatment.overlap")
    for other in others:
        possible = rx.medication_id is None or other.medication_id is None
        if possible and (not name or name != normalized_name(other.medicine_name)):
            continue
        hits = matches[other.pk]
        # Bind consent to both schedules and every matching row, not just the count.
        token = signer.signature(
            json.dumps([version, preview_version(other), hits], cls=DjangoJSONEncoder)
        )
        yield Overlap(other, possible, hits[0][1], hits[-1][1], len(hits), token)


def validate_planned_time(rx, at):
    if rx.course_id and rx.course.pet.before_birth(at):
        raise ValidationError(
            "Плановый приём раньше даты рождения питомца по времени Екатеринбурга. Проверьте график и дату рождения."
        )


def publication_plan(rx, count):
    from medications.presentation import release_change, snapshot

    if rx.medication_id or rx.release_snapshot:
        current = snapshot(rx.medication) if rx.medication_id else None
        if current != rx.release_snapshot:
            raise ValidationError(release_change(rx.release_snapshot, current))
    if error := publication_error(count):
        raise ValidationError(error)
    if not rx.course.start_date <= rx.start_date <= rx.end_date <= rx.course.end_date:
        raise ValidationError("Проверьте даты курса и назначения.")
    # Local datetimes differing only by fold compare equal. Convert before
    # Django deduplicates the IN list so a repeated hour keeps both instants.
    events = islice(planned_events(rx, slot_pairs(rx)), count + 1)
    times = [at.astimezone(UTC) for at in events]
    for at in times:
        validate_planned_time(rx, at)
    if len(times) != count:
        raise ValidationError("Число приёмов не совпало с предпросмотром. График не опубликован.")
    version = preview_version(rx)
    overlaps = list(find_overlaps(rx, times, version))
    if overlaps:
        version = sha256("".join(o.token for o in overlaps).encode()).hexdigest()
    return Publication(times, overlaps, version)


@contextmanager
def schedule_write():
    # SQLite uses BEGIN IMMEDIATE (config.settings) before the first read.
    # On databases with row locks the joined pet serializes different drafts.
    try:
        with transaction.atomic():
            yield
    except OperationalError as exc:
        # Shared-cache SQLite can return LOCKED immediately instead of waiting.
        code = getattr(exc.__cause__, "sqlite_errorcode", 0)
        if (code & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        raise ValidationError("Календарь обновляется. Проверьте график ещё раз.") from exc


def owned_prescriptions(user):
    return (
        Prescription.objects.select_related("course__pet")
        .prefetch_related("slots")
        .filter(course__pet__owner=user, course__deleted_at=None)
    )


def publish(pk, *, user, expected_version, confirmations=()):
    with schedule_write():
        rx = owned_prescriptions(user).select_for_update().get(pk=pk)
        return _publish(rx, expected_version, confirmations)


def _publish(rx, expected_version, confirmations):
    if rx.published_at:
        return False
    plan = publication_plan(rx, summary(rx)["count"])
    if expected_version != plan.version:
        raise ValidationError("График не опубликован. Проверьте назначение ещё раз и подтвердите.")
    if sorted(confirmations) != sorted(o.token for o in plan.overlaps):
        raise ValidationError("Подтвердите каждое пересечение или измените график.")
    for batch in batched(plan.times, 500):
        Intake.objects.bulk_create([Intake(prescription=rx, planned_at=at) for at in batch])
    rx.published_at = timezone.now()
    rx.save(update_fields=["published_at"])
    return True


@transaction.atomic
def close(pk):
    rx = Prescription.objects.select_for_update().get(pk=pk)
    if not rx.published_at or rx.closed_at:
        return
    rx.closed_at = timezone.now()
    rx.save(update_fields=["closed_at"])
    rx.intakes.filter(status=Intake.Status.PLANNED, planned_at__gt=rx.closed_at).update(
        status=Intake.Status.CANCELLED
    )


# A one-day typo changes the instant by 24 hours. Crossing midnight need not.
CONFIRM_DEVIATION = timedelta(days=1)


def actual_time_error(actual_at, birth_date, now):
    if not isinstance(actual_at, datetime) or timezone.is_naive(actual_at) or actual_at.year < 2:
        return "Укажите фактическое время приёма."
    if actual_at > now:
        return "Указано фактическое время в будущем."
    if birth_date and timezone.localdate(actual_at, BIRTH_ZONE) < birth_date:
        return f"Время приёма раньше даты рождения питомца ({birth_date:%d.%m.%Y}, {zone_name(BIRTH_ZONE)})."
    return ""


def recorded_time_error(row, as_of):
    """Evaluate the current mark without treating a large deviation as impossible."""
    if row.prescription.course.pet.before_birth(row.planned_at):
        return "Плановый приём раньше даты рождения питомца."
    return mark_time_error(row, as_of)


def mark_time_error(row, as_of):
    if row.status != Intake.Status.TAKEN:
        return ""
    if error := actual_time_error(row.actual_at, row.prescription.course.pet.birth_date, as_of):
        return error
    if row.marked_at and row.actual_at > row.marked_at:
        return "Фактическое время позже момента сохранения отметки."
    return ""


class TimeConfirmationRequired(ValidationError):
    def __init__(self, token, planned, actual):
        self.token = token

        def display(value):
            local = timezone.localtime(value)
            return f"{local:%d.%m.%Y} {local.time().isoformat()} UTC{local:%z}"

        super().__init__(
            f"По плану {display(planned)}, фактически {display(actual)} ({zone_name(timezone.get_current_timezone_name())}). "
            "Разница не меньше суток. Проверьте, нет ли опечатки в дате."
        )


def validate_mark(row, user, status, actual_at, now, confirmation):
    if status == Intake.Status.SKIPPED and actual_at is None:
        return
    if status != Intake.Status.TAKEN:
        raise ValidationError("Проверьте результат и фактическое время.")
    pet = row.prescription.course.pet
    if error := actual_time_error(actual_at, pet.birth_date, now):
        raise ValidationError(error)
    actual = actual_at.astimezone(UTC)
    if abs(actual - row.planned_at) >= CONFIRM_DEVIATION:
        values = (
            user.pk,
            pet.pk,
            pet.birth_date,
            row.pk,
            row.revision,
            row.status,
            row.planned_at.isoformat(),
            actual.isoformat(),
        )
        token = signing.Signer(salt="treatment.actual_at").signature(
            json.dumps(values, cls=DjangoJSONEncoder)
        )
        if confirmation != token:
            raise TimeConfirmationRequired(token, row.planned_at, actual)


def locked_intakes():
    # Lock the pet together with the event so birth date edits cannot slip in.
    return Intake.objects.select_for_update().select_related("prescription__course__pet")


@schedule_write()
def mark(pk, user, status, actual_at=None, *, revision=0, confirmation=None):
    row = (
        locked_intakes()
        .filter(pk=pk, prescription__course__pet__in=Pet.objects.visible(user))
        .first()
    )
    now = timezone.now()
    if not row or not row.can_mark_at(now) or row.revision != revision:
        return 0
    validate_mark(row, user, status, actual_at, now, confirmation)
    validate_planned_time(row.prescription, row.planned_at)
    row.status = status
    row.actual_at = actual_at
    row.marked_by = user
    row.marked_at = now
    row.save(update_fields=["status", "actual_at", "marked_by", "marked_at"])
    return 1


@schedule_write()
def correct_mark(pk, user, *, revision, reason, status, actual_at=None, confirmation=None):
    """Return False if this version of the mark is no longer editable."""
    row = locked_intakes().filter(pk=pk).first()
    now = timezone.now()
    if not row or not row.can_correct(user, now) or row.revision != revision:
        return False
    validate_mark(row, user, status, actual_at, now, confirmation)
    # Telegram keeps seconds, while the website displays and accepts whole minutes.
    if (
        row.status == status
        and not mark_time_error(row, now)
        and (
            not actual_at
            or row.actual_at.replace(second=0, microsecond=0)
            == actual_at.replace(second=0, microsecond=0)
        )
    ):
        raise ValidationError("Измените результат или фактическое время приёма.")

    return _save_correction(row, user, reason, status, actual_at, now)


@schedule_write()
def undo_mark(pk, user, *, revision, reason):
    row = locked_intakes().filter(pk=pk).first()
    now = timezone.now()
    if not row or not row.can_correct(user, now) or row.revision != revision:
        return False
    return _save_correction(row, user, reason, Intake.Status.PLANNED, None, now)


def _save_correction(row, user, reason, status, actual_at, now):
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("Укажите причину исправления.")
    IntakeCorrection._meta.get_field("reason").run_validators(reason)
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
    cleared = status == Intake.Status.PLANNED
    row.marked_by = None if cleared else user
    row.marked_at = None if cleared else now
    row.revision += 1
    row.save(update_fields=["status", "actual_at", "marked_by", "marked_at", "revision"])
    return True
