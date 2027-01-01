"""Read-only projections of scheduled sends. Card edits are not new messages."""

from datetime import timedelta
from zoneinfo import ZoneInfo

from django.core.paginator import Paginator
from django.db.models import Count, Max, Min, Q, Value

from .digests import KINDS, windows
from .models import Digest, Reminder
from .timing import GRACE


def scheduler_warning(status, now):
    if not status or not status.completed_at:
        return "Пока нет данных о завершении полного прохода. Сверяйтесь с календарём."
    if status.completed_at < now - timedelta(minutes=3):
        return (
            "За последние 3 минуты планировщик не завершил полный проход. Сверяйтесь с календарём."
        )
    return ""


def digest_uncertain(account, status, now):
    """Missing jobs before the first full check are not evidence of failed sends."""
    if not any(getattr(account, kind + "_time") for kind in KINDS):
        return False
    first = status.checked_at if status and status.checked_at else now
    if status and status.history_start:
        first = status.history_start + GRACE
    subscribed = account.subscriptions.aggregate(at=Min("started_at"))["at"]
    if not subscribed:
        return False
    start = max(subscribed, now - timedelta(days=8))
    if first <= start:
        return False
    for kind in KINDS:
        when = getattr(account, kind + "_time")
        if when:
            for day, due, deadline in windows(start, first, ZoneInfo(account.zone), kind, when):
                if (
                    account.enabled_through(due, deadline)
                    and not Digest.objects.filter(account=account, kind=kind, day=day).exists()
                ):
                    return True
    return False


def queue_summary(now):
    """Only materialized outbound jobs. Respect leases and Telegram retry delays."""
    pending = overdue = 0
    oldest = None
    for model in (Reminder, Digest):
        late = Q(next_try__lt=now)
        counts = model.objects.filter(state=Reminder.State.PENDING).aggregate(
            pending=Count("pk"),
            overdue=Count("pk", filter=late),
            oldest=Min("next_try", filter=late),
        )
        pending += counts["pending"]
        overdue += counts["overdue"]
        if counts["oldest"] and (not oldest or counts["oldest"] < oldest):
            oldest = counts["oldest"]
    return {"pending": pending, "overdue": overdue, "age": now - oldest if oldest else None}


def age_label(age):
    if age is None:
        return "—"
    seconds = int(age.total_seconds())
    if not seconds:
        return "менее секунды"
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours} ч {minutes} мин {seconds} с"


def last_accepted(*sources):
    times = (source.aggregate(at=Max("sent_at"))["at"] for source in sources)
    return max(filter(None, times), default=None)


def outcome(job):
    state = Reminder.State
    if job.sent_at or job.state == state.SENT:
        label = "Telegram принял сообщение"
        if job.send_errors:
            label += " после повторной попытки"
        if job.state == state.FAILED:
            label += ". Не удалось обновить карточку"
        return label
    if job.state == state.PENDING:
        return "Временная ошибка. Ожидается новая попытка" if job.send_errors else "В очереди"
    if job.state == state.EXPIRED:
        return "Окно отправки истекло"
    if job.stop_reason:
        return job.get_stop_reason_display()
    if job.state == state.FAILED:
        return "Ошибка отправки" if job.send_errors else "Отправка не подтверждена"
    return "Завершено. Причина неизвестна"


def history_page(reminders, digests, number):
    # Page the combined timeline in SQL. Hydrate only this page, with the same
    # recipient and access filters even if a subscription disappeared meanwhile.
    def keys(source, digest):
        return (
            source.order_by()
            .annotate(is_digest=Value(digest))
            .values_list("due_at", "is_digest", "pk")
        )

    timeline = (
        keys(reminders, False)
        .union(keys(digests, True), all=True)
        .order_by("-due_at", "is_digest", "-pk")
    )
    page = Paginator(timeline, 10).get_page(number)
    ids = list(page)
    cards = reminders.select_related("subscription__pet").in_bulk(
        [pk for _, digest, pk in ids if not digest]
    )
    summaries = digests.in_bulk([pk for _, digest, pk in ids if digest])
    entries = []
    for _, digest, pk in ids:
        job = (summaries if digest else cards).get(pk)
        if not job:
            continue
        if digest:
            kind = KINDS.get(job.kind)
            title = f"Сводка · {kind[0]}" if kind else "Сводка"
            if job.kind == "evening":
                title = "Вечерняя сводка"
        else:
            title = job.notification_type
        entries.append(
            {
                "title": title,
                "pet": None if digest else job.subscription.pet,
                "due_at": job.due_at,
                "sent_at": job.sent_at,
                "accepted": bool(job.sent_at or job.state == Reminder.State.SENT),
                "outcome": outcome(job),
                "retry_at": job.next_try
                if job.state == Reminder.State.PENDING and job.send_errors
                else None,
            }
        )
    page.object_list = entries
    return page
