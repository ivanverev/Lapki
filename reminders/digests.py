"""Opt-in daily and weekly messages, sent by the existing minute worker."""

from datetime import UTC, datetime, time, timedelta
from html import escape
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Prefetch, Q
from django.utils import timezone

from pets.civil import civil_dates
from pets.zones import zone_name
from treatment.models import Course, Intake
from treatment.services.reporting import calculate_adherence, medicine_progress

from . import accounts, messages, telegram
from .models import Digest, DigestSchedule, DispatchStatus, Reminder, TelegramAccount
from .timing import GRACE, LEASE, MAX_ATTEMPTS

KINDS = {
    "morning": ("Утренний план", time(8)),
    "evening": ("Вечерняя сводка", time(21)),
    "weekly": ("Прошлая неделя", time(9)),
    "ending": ("Окончание курса", time(10)),
}


def settings_version(account):
    from django.core import signing

    return signing.dumps(
        [account.pk, account.zone, {kind: str(getattr(account, kind + "_time")) for kind in KINDS}],
        salt="digest.settings",
    )


@transaction.atomic
def update_times(account, user, version, values):
    from django.core import signing

    current = TelegramAccount.objects.select_for_update().filter(pk=account.pk, user=user).first()
    if not current:
        return False
    try:
        pk, zone, original = signing.loads(version, salt="digest.settings")
    except signing.BadSignature:
        return False
    if pk != current.pk or zone != current.zone:
        return False
    changed = []
    for kind in KINDS:
        field = kind + "_time"
        value = values[field]
        if str(value) == original[kind]:
            continue
        if str(getattr(current, field)) != original[kind] and getattr(current, field) != value:
            return False
        setattr(current, field, value)
        changed.append(field)
    if changed:
        current.save(update_fields=changed)
    return True


def due_time(day, when, zone):
    # First occurrence only. Round-trip to exclude nonexistent wall times.
    if when is None:
        return None
    wall = datetime.combine(day, when)
    at = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
    return at if at.astimezone(zone).replace(tzinfo=None) == wall else None


@transaction.atomic
def record_schedule(account, now, *, observed=False):
    current = {
        row.kind: row
        for row in account.digestschedule_set.select_for_update().filter(ended_at=None)
    }
    for kind in KINDS:
        when = getattr(account, kind + "_time")
        old = current.get(kind)
        if old:
            if old.when == when and old.zone == account.zone:
                continue
            # A change noticed only on a worker pass has no reliable change time.
            old.ended_at = old.started_at if observed else now
            old.save(update_fields=["ended_at"])
        if when:
            DigestSchedule.objects.create(
                account=account, kind=kind, zone=account.zone, when=when, started_at=now
            )


def windows(start, stop, zone, kind, when):
    day = start.astimezone(zone).date()
    while day <= stop.astimezone(zone).date():
        due = due_time(day, when, zone)
        if due and start <= due < stop and (kind != "weekly" or day.weekday() == 0):
            end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone).astimezone(UTC)
            if due < stop - GRACE or end <= stop:
                yield day, due, min(due + GRACE, end)
        day += timedelta(days=1)


def recover(previous, now):
    # Follow the same retention horizon as dispatch. Never put old windows in the send queue.
    start = max(previous, now - timedelta(days=9))
    schedules = DigestSchedule.objects.filter(
        Q(ended_at=None) | Q(ended_at__gt=start), started_at__lt=now, account__user__is_active=True
    ).select_related("account__user__time_preference")
    for row in schedules.iterator():
        account = row.account
        if not row.ended_at and (
            getattr(account, row.kind + "_time") != row.when or account.zone != row.zone
        ):
            continue
        zone = ZoneInfo(row.zone)
        for day, due, deadline in windows(
            max(start, row.started_at), now, zone, row.kind, row.when
        ):
            if row.ended_at and row.ended_at <= deadline:
                continue
            if not account.enabled_through(due, deadline):
                continue
            key = {"account": account, "kind": row.kind, "day": day}
            if Digest.objects.filter(**key).exists():
                continue
            job = Digest(**key, due_at=due, next_try=due, state=Reminder.State.EXPIRED)
            with timezone.override(zone):
                if _content(job, due, historical=True):
                    Digest.objects.bulk_create([job], ignore_conflicts=True)


def enqueue(now):
    now = now.astimezone(UTC)
    enabled = Q()
    for kind in KINDS:
        enabled |= Q(**{kind + "_time__isnull": False})
    eligible = (
        TelegramAccount.objects.filter(
            enabled,
            user__is_active=True,
            blocked=False,
            enabled_since__lte=now,
            subscriptions__isnull=False,
        )
        .select_related("user__time_preference")
        .prefetch_related(
            Prefetch(
                "digestschedule_set",
                queryset=DigestSchedule.objects.filter(ended_at=None),
                to_attr="active_schedules",
            )
        )
        .distinct()
    )
    jobs = []
    for account in eligible.iterator(chunk_size=200):
        # Existing installations may predate the schedule history.
        if {(row.kind, row.when, row.zone) for row in account.active_schedules} != {
            (k, getattr(account, k + "_time"), account.zone)
            for k in KINDS
            if getattr(account, k + "_time")
        }:
            record_schedule(account, now, observed=True)
            account.active_schedules = account.digestschedule_set.filter(ended_at=None)
        since = {row.kind: row.started_at for row in account.active_schedules}
        zone = ZoneInfo(account.zone)
        day = now.astimezone(zone).date()
        for kind in KINDS:
            if kind == "weekly" and day.weekday() != 0:
                continue
            at = due_time(day, getattr(account, kind + "_time"), zone)
            if (
                at
                and kind in since
                and max(now - GRACE, account.enabled_since, since[kind]) <= at <= now
            ):
                jobs.append(Digest(account=account, kind=kind, day=day, due_at=at, next_try=at))
    if jobs:
        known = set(
            Digest.objects.filter(day__in={job.day for job in jobs}).values_list(
                "account_id", "kind", "day"
            )
        )
        Digest.objects.bulk_create(
            [job for job in jobs if (job.account_id, job.kind, job.day) not in known],
            ignore_conflicts=True,
        )


def ending_courses(pets, day, *, as_of=None):
    return (
        Course.objects.filter(
            Q(end_date=day + timedelta(days=1), start_date__lte=day)
            | Q(start_date=day, end_date=day),
            pet__in=pets,
            deleted_at=None,
            **(
                {"prescriptions__published_at__lte": as_of}
                if as_of
                else {"prescriptions__published_at__isnull": False}
            ),
            prescriptions__closed_at=None,
        )
        .select_related("pet")
        .distinct()
    )


def completion(taken, total, percent):
    value = f"{percent:g}".replace(".", ",")
    return f"{taken} из {total} ({value}%)"


def statistics(rows, weekly, now):
    rows = list(rows)
    groups = medicine_progress(rows, as_of=now)
    summary = calculate_adherence(groups)
    counts = summary["counts"]
    if summary["total"]:
        done = completion(counts["taken"], summary["total"], summary["percent"])
        yield f"Наступившие приёмы · Выполнено {done} · Пропущено {counts['skipped']} · Без отметки {counts['due']}"
        if counts.get("invalid"):
            yield f"Проверьте время на сайте · {counts['invalid']}"
    if not weekly:
        upcoming = sum(row.in_plan and row.state_at(now) == "upcoming" for row in rows)
        if upcoming:
            yield f"Предстоит сегодня · {upcoming}"
    for group in groups:
        if group["total"]:
            done = completion(group["taken"], group["total"], group["percent"])
            yield (
                f"{escape(group['pet'].name)} · {escape(group['name'])} — {done}"
                f" · без отметки {group['due']}"
            )


def content(job, now):
    with timezone.override(job.account.zone):
        return _content(job, now)


def digest_pets(job):
    return accounts.active_pets(job.account).filter(
        subscriptions__in=job.account.subscriptions.filter(started_at__lte=job.due_at)
    )


def _content(job, now, *, historical=False):
    account, day, kind = job.account, job.day, job.kind
    pets = digest_pets(job)
    title = KINDS[kind][0]
    if kind == "ending":
        lines = (
            f"{escape(course.pet.name)} · {escape(course.title)} — {course.end_date:%d.%m.%Y} ({zone_name(course.schedule_zone)})"
            for course in ending_courses(pets, day, as_of=now if historical else None)
        )
    else:
        weekly = kind == "weekly"
        start = day - timedelta(days=7) if weekly else day
        stop = day if weekly else day + timedelta(days=1)
        rows = (
            Intake.objects.plan()
            .filter(
                civil_dates(start, stop),
                prescription__course__pet__in=pets,
            )
            .select_related("prescription__course__pet")
        )
        if historical:
            rows = rows.filter(prescription__published_at__lte=now)
        if kind == "morning":
            if not rows.exists():
                return None
            text, buttons = messages.today(rows[:40], day, now)
            return f"<b>{title}</b>\n{text}", buttons
        period = f"{start:%d.%m} – {day - timedelta(days=1):%d.%m}" if weekly else f"{day:%d.%m}"
        title += " · " + period
        lines = statistics(rows, weekly, now)
    result = [f"<b>{title}</b> · {zone_name(account.zone)}"]
    length = len(result[0])
    for line in lines:
        length += messages.visible_length(line) + 1
        if length > 3700:
            result.append("Подробности смотрите на сайте.")
            break
        result.append(line)
    if len(result) == 1:
        return None
    return "\n".join(result), [[messages.today_button()], [messages.home_button()]]


def stopped(job, now, *, attempts):
    account = job.account
    zone = ZoneInfo(account.zone)
    due = due_time(job.day, getattr(account, job.kind + "_time"), zone)
    active = account.digestschedule_set.filter(
        kind=job.kind,
        zone=account.zone,
        when=getattr(account, job.kind + "_time"),
        started_at__lte=job.due_at,
        ended_at=None,
    ).exists()
    if (due != job.due_at or not active) and not attempts:
        # A new zone can move this day's summary later. Release only keys for
        # which no worker could have contacted Telegram.
        job.delete()
        return True
    if not account.user.is_active or due != job.due_at or not active:
        result = job.cancelled()
    elif job.due_at < now - GRACE or job.day != timezone.localdate(now, zone):
        day_end = datetime.combine(job.day + timedelta(days=1), time.min, tzinfo=zone)
        if account.enabled_through(job.due_at, min(job.due_at + GRACE, day_end)):
            if not attempts and not content(job, job.due_at):
                result = {"state": Reminder.State.FINISHED, "stop_reason": Digest.Stop.EMPTY}
            else:
                result = {"state": Reminder.State.FAILED if attempts else Reminder.State.EXPIRED}
        else:
            result = job.cancelled(account, job.due_at)
    elif account.blocked or not account.enabled_since or account.enabled_since > job.due_at:
        result = job.cancelled(account, job.due_at)
    else:
        return False
    Digest.objects.filter(pk=job.pk).update(**result)
    return True


@transaction.atomic
def claim(pk, now):
    job = (
        Digest.objects.select_for_update()
        .select_related("account__user__time_preference")
        .filter(pk=pk, state=Reminder.State.PENDING, next_try__lte=now)
        .first()
    )
    if not job or stopped(job, now, attempts=job.attempts):
        return None
    job.attempts += 1
    job.next_try = now + LEASE
    job.save(update_fields=["attempts", "next_try"])
    return job


def deliver(pk):
    now = timezone.now().astimezone(UTC)
    job = claim(pk, now)
    if not job:
        return
    claimed = Digest.objects.filter(pk=pk, next_try=job.next_try, state=Reminder.State.PENDING)
    pet_ids = set(digest_pets(job).values_list("pk", flat=True))
    payload = content(job, now)
    with transaction.atomic():
        live = claimed.select_for_update().select_related("account__user__time_preference").first()
        if not live or stopped(live, timezone.now(), attempts=job.attempts - 1):
            return
        if (
            live.account.zone != job.account.zone
            or live.account.chat_id != job.account.chat_id
            or pet_ids != set(digest_pets(live).values_list("pk", flat=True))
        ):
            claimed.update(**job.cancelled())
            return
        if not payload:
            claimed.update(state=Reminder.State.FINISHED, stop_reason=Digest.Stop.EMPTY)
            return
    try:
        telegram.send(job.account.chat_id, *payload)
    except telegram.TelegramError as error:
        if error.status == 403:
            accounts.set_enabled(job.account, False, blocked=True)
        delay = max(error.retry_after, 15 * 2 ** (job.attempts - 1))
        retry = timezone.now() + timedelta(seconds=delay)
        if (
            error.status in (400, 401, 403, 404)
            or job.attempts >= MAX_ATTEMPTS
            or retry > job.due_at + GRACE
        ):
            claimed.update(state=Reminder.State.FAILED, **job.send_failure(error.status))
        else:
            claimed.update(next_try=retry, **job.send_failure(error.status))
    else:
        sent_at = timezone.now()
        with transaction.atomic():
            DispatchStatus.record_send(sent_at)
            claimed.update(state=Reminder.State.SENT, sent_at=sent_at)


def dispatch(now, limit):
    enqueue(now)
    ready = Digest.objects.filter(state=Reminder.State.PENDING, next_try__lte=now)
    for pk in list(ready.order_by("next_try", "pk").values_list("pk", flat=True)[:limit]):
        deliver(pk)
    DigestSchedule.objects.filter(ended_at__lt=now - timedelta(days=9)).delete()
    Digest.objects.filter(day__lt=now.astimezone(UTC).date() - timedelta(days=8)).delete()
