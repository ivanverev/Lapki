"""Opt-in daily and weekly messages, sent by the existing minute worker."""

from datetime import datetime, time, timedelta
from html import escape

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from treatment.models import Course, Intake
from treatment.services.reporting import calculate_adherence, medicine_progress
from treatment.services.schedule import midnight

from . import accounts, messages, telegram
from .models import Digest, Reminder, TelegramAccount
from .timing import GRACE, LEASE, MAX_ATTEMPTS

KINDS = {
    "morning": ("Утренний план", time(8)),
    "evening": ("Вечерняя сводка", time(21)),
    "weekly": ("Прошлая неделя", time(9)),
    "ending": ("Окончание курса", time(10)),
}


def enqueue(now):
    current = timezone.localtime(now)
    start = current - GRACE
    # A summary belongs to its local date. Do not send yesterday's plan after midnight.
    lower = start.time() if start.date() == current.date() else time.min
    window = Q()
    for kind in KINDS:
        window |= Q(**{kind + "_time__range": (lower, current.time())})
    eligible = TelegramAccount.objects.filter(
        window,
        user__is_active=True,
        blocked=False,
        enabled_since__lte=now,
        subscriptions__isnull=False,
    ).distinct()
    jobs = []
    for account in eligible:
        for kind in KINDS:
            when = getattr(account, kind + "_time")
            if not when or (kind == "weekly" and current.weekday() != 0):
                continue
            at = timezone.make_aware(datetime.combine(current.date(), when))
            if max(start, account.enabled_since) <= at <= current:
                jobs.append(
                    Digest(
                        account=account,
                        kind=kind,
                        day=current.date(),
                        due_at=at,
                        next_try=at,
                    )
                )
    if jobs:
        known = set(Digest.objects.filter(day=current.date()).values_list("account_id", "kind"))
        Digest.objects.bulk_create(
            [job for job in jobs if (job.account_id, job.kind) not in known],
            ignore_conflicts=True,
        )


def ending_courses(pets, day):
    return (
        Course.objects.filter(
            Q(end_date=day + timedelta(days=1), start_date__lte=day)
            | Q(start_date=day, end_date=day),
            pet__in=pets,
            deleted_at=None,
            prescriptions__published_at__isnull=False,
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
        yield f"Выполнено {done} · Пропущено {counts['skipped']} · Без отметки {counts['due']}"
        if counts.get("invalid"):
            yield f"Проверьте время на сайте · {counts['invalid']}"
    if not weekly:
        upcoming = sum(row.status == Intake.Status.PLANNED and row.planned_at > now for row in rows)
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
    account, day, kind = job.account, job.day, job.kind
    pets = accounts.active_pets(account).filter(
        subscriptions__in=account.subscriptions.filter(started_at__lte=job.due_at)
    )
    title = KINDS[kind][0]
    if kind == "ending":
        lines = (
            f"{escape(course.pet.name)} · {escape(course.title)} — {course.end_date:%d.%m.%Y}"
            for course in ending_courses(pets, day)
        )
    else:
        weekly = kind == "weekly"
        start = day - timedelta(days=7) if weekly else day
        stop = day if weekly else day + timedelta(days=1)
        rows = (
            Intake.objects.filter(
                prescription__course__pet__in=pets,
                prescription__course__deleted_at=None,
                prescription__published_at__isnull=False,
                planned_at__gte=midnight(start),
                planned_at__lt=midnight(stop),
            )
            .exclude(status="cancelled")
            .select_related("prescription__course__pet")
        )
        if kind == "morning":
            if not rows.exists():
                return None
            text, buttons = messages.today(rows[:40], day)
            return f"<b>{title}</b>\n{text}", buttons
        period = f"{start:%d.%m} – {day - timedelta(days=1):%d.%m}" if weekly else f"{day:%d.%m}"
        title += " · " + period
        lines = statistics(rows, weekly, now)
    result = [f"<b>{title}</b>"]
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


@transaction.atomic
def claim(pk, now):
    job = (
        Digest.objects.select_for_update()
        .select_related("account__user")
        .filter(
            pk=pk,
            state=Reminder.State.PENDING,
            next_try__lte=now,
        )
        .first()
    )
    if not job:
        return None
    account = job.account
    if (
        not account.enabled_since
        or account.enabled_since > job.due_at
        or not account.user.is_active
        or account.blocked
        or getattr(account, job.kind + "_time") != timezone.localtime(job.due_at).time()
        or job.due_at < now - GRACE
        or job.day != timezone.localdate(now)
    ):
        job.state = Reminder.State.FINISHED
        job.save(update_fields=["state"])
        return None
    job.attempts += 1
    job.next_try = now + LEASE
    job.save(update_fields=["attempts", "next_try"])
    return job


def deliver(pk):
    now = timezone.now()
    job = claim(pk, now)
    if not job:
        return
    claimed = Digest.objects.filter(pk=pk, next_try=job.next_try, state=Reminder.State.PENDING)
    payload = content(job, now)
    if not payload:
        claimed.update(state=Reminder.State.FINISHED)
        return
    if not claimed.exists():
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
            claimed.update(state=Reminder.State.FAILED)
        else:
            claimed.update(next_try=retry)
    else:
        claimed.update(state=Reminder.State.SENT)


def dispatch(now, limit):
    enqueue(now)
    ready = Digest.objects.filter(state=Reminder.State.PENDING, next_try__lte=now)
    for pk in list(ready.order_by("next_try", "pk").values_list("pk", flat=True)[:limit]):
        deliver(pk)
    Digest.objects.filter(day__lt=timezone.localdate(now) - timedelta(days=7)).delete()
