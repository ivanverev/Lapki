"""Database-backed delivery. Never hold a database lock while contacting Telegram."""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import (
    Case,
    DurationField,
    Exists,
    ExpressionWrapper,
    F,
    IntegerField,
    OuterRef,
    Q,
    When,
)
from django.db.models.functions import Cast, Least
from django.utils import timezone

from treatment.models import Intake

from . import digests, messages, telegram
from .accounts import set_enabled
from .models import BotUpdate, DispatchStatus, EnabledPeriod, Pairing, Reminder
from .timing import BUTTON_TTL, GRACE, LEASE, MAX_ATTEMPTS

logger = logging.getLogger(__name__)

BATCH_SIZE = 200
RECOVERY_SPAN = timedelta(days=1)


def unqueued():
    # Join through the pet once, so each row is one (intake, recipient) pair.
    path = "prescription__course__pet__subscriptions"
    rule = "prescription__course__pet__family_rule"
    scheduled = (
        Intake.objects.filter(
            status="planned",
            # A planned intake with history was explicitly unmarked, even if
            # no worker had seen it before. Never start a new delivery cycle.
            revision=0,
            prescription__published_at__lte=F("planned_at"),
            prescription__closed_at=None,
            prescription__course__deleted_at=None,
        )
        .annotate(
            recipient=F(path + "__pk"),
            backup_id=F(rule + "__backup_id"),
            rule_id=F(rule + "__pk"),
            rule_start=F(rule + "__started_at"),
            delay=F(rule + "__delay_minutes"),
            subscribed=F(path + "__started_at"),
            skip_through=F(path + "__skip_through"),
            enabled=F(path + "__account__enabled_since"),
            account_id=F(path + "__account_id"),
            blocked=F(path + "__account__blocked"),
            active=F(path + "__account__user__is_active"),
            user_id=F(path + "__account__user_id"),
            access_user=F(path + "__access__user_id"),
            access_pet=F(path + "__access__pet_id"),
            access_start=F(path + "__access__created_at"),
        )
        .filter(active=True, subscribed__lte=F("planned_at"))
        .filter(
            Q(user_id=F("prescription__course__pet__owner_id"))
            | Q(
                access_user=F("user_id"),
                access_pet=F("prescription__course__pet_id"),
                access_start__lte=F("planned_at"),
            )
        )
        .filter(Q(skip_through=None) | Q(planned_at__gt=F("skip_through")))
        .annotate(
            alert_rule=Case(
                When(backup_id=F("recipient"), rule_start__lte=F("planned_at"), then=F("rule_id"))
            ),
            offset=ExpressionWrapper(
                Cast("delay", IntegerField()) * timedelta(minutes=1), output_field=DurationField()
            ),
        )
        .annotate(
            due=Case(
                When(alert_rule__isnull=False, then=F("planned_at") + F("offset")),
                default=F("planned_at"),
            )
        )
    )
    known = Reminder.objects.filter(
        subscription_id=OuterRef("recipient"), intake_id=OuterRef("pk"), repeat=False
    )
    return scheduled.filter(~Exists(known)).values(
        "pk", "recipient", "planned_at", "alert_rule", "due"
    )


def create_jobs(rows, state):
    Reminder.objects.bulk_create(
        [
            Reminder(
                intake_id=row["pk"],
                subscription_id=row["recipient"],
                family_rule_id=row["alert_rule"],
                due_at=row["due"],
                next_try=row["due"],
                state=state,
            )
            for row in rows
        ],
        ignore_conflicts=True,
    )


def enqueue(now):
    candidates = (
        unqueued()
        .filter(
            planned_at__gt=now - BUTTON_TTL,
            planned_at__lte=now,
            enabled__lte=F("planned_at"),
            blocked=False,
            due__gte=now - GRACE,
        )
        .order_by("due", "pk", "recipient")
    )
    # SQLite starts write transactions with BEGIN IMMEDIATE. Stay read-only when idle,
    # then recheck inside the transaction in case a subscription has been removed.
    if not candidates.exists():
        return
    with transaction.atomic():
        create_jobs(candidates[:BATCH_SIZE], Reminder.State.PENDING)


@transaction.atomic
def recover(now):
    status, created = DispatchStatus.objects.select_for_update().get_or_create(
        bot=settings.TELEGRAM_BOT_USERNAME,
        defaults={"checked_at": now, "history_start": now - GRACE, "recovery_from": now},
    )
    if created:
        return
    # A previous pass may have hit its enqueue limit while the window was open.
    start = status.recovery_from or status.checked_at
    stop = min(start + RECOVERY_SPAN, now)
    if start < stop:
        previous = EnabledPeriod.objects.filter(
            account_id=OuterRef("account_id"),
            started_at__lte=OuterRef("planned_at"),
            ended_at__gt=OuterRef("deadline"),
        )
        candidates = (
            unqueued()
            .filter(planned_at__gte=start - BUTTON_TTL, planned_at__lt=stop - GRACE)
            .annotate(deadline=Least(F("due") + GRACE, F("planned_at") + BUTTON_TTL))
            .filter(deadline__gte=start)
            .filter(Q(due__lt=stop - GRACE) | Q(planned_at__lte=stop - BUTTON_TTL))
            .filter(Q(enabled__lte=F("planned_at"), blocked=False) | Exists(previous))
            .values("pk", "recipient", "planned_at", "alert_rule", "due", "deadline")
            .order_by("deadline", "pk", "recipient")
        )
        rows = list(candidates[: BATCH_SIZE + 1])
        create_jobs(rows[:BATCH_SIZE], Reminder.State.EXPIRED)
        # Resume inclusively. The unique key excludes processed peers at the same instant.
        status.recovery_from = rows[-1]["deadline"] if len(rows) > BATCH_SIZE else stop
    status.checked_at = max(status.checked_at, now)
    status.save(update_fields=["checked_at", "recovery_from"])


def detailed():
    return Reminder.objects.select_related(
        "subscription__account__user__time_preference",
        "subscription__access",
        "family_rule__responsible__account__user",
        "family_rule__responsible__access",
        "intake__prescription__course__pet",
        "intake__marked_by",
    )


def has_access(reminder):
    sub = reminder.subscription
    pet = reminder.intake.prescription.course.pet
    if not sub.has_access_to(pet):
        return False
    rule = reminder.family_rule
    # A quiet or blocked primary still has access. The backup has its own window.
    return not rule or (
        rule.pet_id == pet.pk
        and rule.backup_id == sub.pk
        and rule.responsible.account.user_id != sub.account.user_id
        and rule.responsible.has_access_to(pet)
    )


def current_recipient(item):
    sub = item.subscription
    at = item.intake.planned_at
    if sub.started_at > at or (sub.skip_through and at <= sub.skip_through):
        return False
    rule = item.family_rule
    if rule and (
        rule.started_at > at
        or rule.responsible.started_at > at
        or (not item.repeat and item.due_at != at + timedelta(minutes=rule.delay_minutes))
    ):
        return False
    account = sub.account
    return (
        account.enabled_since is not None
        and account.enabled_since <= item.due_at
        and (not (rule or item.automatic) or account.enabled_since <= at)
        and (not item.automatic or account.auto_repeat)
    )


def actionable(row, now):
    return (
        row.status == "planned"
        and row.revision == 0
        and row.prescription.published_at
        and not row.prescription.closed_at
        and not row.prescription.course.deleted_at
        and row.planned_at <= now < row.planned_at + BUTTON_TTL
    )


def due_filter(now):
    finished = Q(state=Reminder.State.SENT) & (
        ~Q(intake__status="planned")
        | Q(intake__revision__gt=0)
        | Q(intake__prescription__closed_at__isnull=False)
        | Q(intake__planned_at__lte=now - BUTTON_TTL)
    )
    return Q(next_try__lte=now) & (Q(state=Reminder.State.PENDING) | finished)


def ready(now):
    # Card edits and expired jobs can wait. New messages have a short delivery window.
    timely = Q(
        state=Reminder.State.PENDING,
        due_at__gte=now - GRACE,
        intake__planned_at__gt=now - BUTTON_TTL,
        intake__status="planned",
        intake__prescription__closed_at=None,
    )
    return Reminder.objects.filter(due_filter(now)).order_by(
        Case(When(timely, then=0), default=1), "next_try", "pk"
    )


def expired_state(item, now, *, attempts):
    """Classify an unsent job even when its buttons have also timed out."""
    row = item.intake
    buttons_end = row.planned_at + BUTTON_TTL
    if now <= item.due_at + GRACE and now < buttons_end:
        return None
    sub = item.subscription
    account = sub.account
    if (
        not actionable(row, row.planned_at)
        or row.prescription.published_at > row.planned_at
        or sub.started_at > row.planned_at
        or (sub.skip_through and row.planned_at <= sub.skip_through)
        or (item.automatic and not account.auto_repeat)
        or not row.planned_at <= item.due_at < buttons_end
    ):
        return Reminder.State.FINISHED
    # A manual snooze can be requested after resuming an existing card.
    start = item.due_at if item.repeat and not item.automatic else row.planned_at
    active = not account.blocked and account.enabled_since and account.enabled_since <= start
    if (
        not active
        and not EnabledPeriod.objects.filter(
            account=account,
            started_at__lte=start,
            ended_at__gt=min(item.due_at + GRACE, buttons_end),
        ).exists()
    ):
        return Reminder.State.FINISHED
    return Reminder.State.FAILED if attempts else Reminder.State.EXPIRED


@transaction.atomic
def claim_delivery(pk, now):
    item = detailed().select_for_update().filter(due_filter(now), pk=pk).first()
    if not item:
        return None
    account = item.subscription.account
    if not has_access(item):
        Reminder.objects.filter(pk=pk).update(state=Reminder.State.FINISHED)
        return None
    state = None
    if item.state == Reminder.State.PENDING:
        state = expired_state(item, now, attempts=item.attempts)
    if state:
        Reminder.objects.filter(pk=pk).update(state=state)
        return None
    if account.blocked or (
        item.state == Reminder.State.PENDING
        and (not current_recipient(item) or not actionable(item.intake, now))
    ):
        Reminder.objects.filter(pk=pk).update(state=Reminder.State.FINISHED)
        return None
    item.next_try = now + LEASE
    item.attempts += 1
    item.save(update_fields=["next_try", "attempts"])
    return item


@transaction.atomic
def record_sent(claimed, item, message_id, sent_at):
    receipt = {
        "state": Reminder.State.SENT,
        "sent_at": sent_at,
        "message_id": message_id,
        "next_try": sent_at,
        "attempts": 0,
    }
    if not claimed.update(**receipt):
        # An undo can finish the job while Telegram is accepting the send.
        # Keep its message id for editing, without scheduling an auto-repeat.
        Reminder.objects.filter(
            pk=item.pk,
            next_try=item.next_try,
            state=Reminder.State.FINISHED,
            message_id=None,
            intake__revision__gt=0,
        ).update(**receipt)
        return
    account = item.subscription.account
    if item.repeat or not account.auto_repeat:
        return
    at = sent_at + timedelta(minutes=account.repeat_minutes)
    if at < item.intake.planned_at + BUTTON_TTL:
        Reminder.objects.get_or_create(
            subscription=item.subscription,
            intake=item.intake,
            repeat=True,
            defaults={
                "automatic": True,
                "family_rule_id": item.family_rule_id,
                "due_at": at,
                "next_try": at,
            },
        )


def deliver(pk):
    item = claim_delivery(pk, timezone.now())
    if not item:
        return
    account = item.subscription.account
    # Guard the result as well as the claim in case a worker exceeded its lease.
    claimed = Reminder.objects.filter(pk=pk, state=item.state, next_try=item.next_try)
    try:
        if item.state == Reminder.State.PENDING:
            card = messages.card(item)
            # Recheck after rendering, outside the claim transaction and before network I/O.
            live = detailed().filter(pk=pk, state=item.state, next_try=item.next_try).first()
            if not live:
                return
            now = timezone.now()
            # The claim reserved an attempt, but Telegram has not been called yet.
            attempts = live.attempts - 1
            state = expired_state(live, now, attempts=attempts)
            if state:
                claimed.update(state=state, attempts=attempts)
                return
            if (
                live.family_rule_id != item.family_rule_id
                or live.subscription.account.chat_id != account.chat_id
                or live.subscription.account.blocked
                or not has_access(live)
                or not current_recipient(live)
                or not actionable(live.intake, now)
                or live.due_at > now
            ):
                claimed.update(state=Reminder.State.FINISHED)
                return
            if live.subscription.account.zone != account.zone:
                card = messages.card(live)
            result = telegram.send(account.chat_id, *card)
            record_sent(claimed, item, result["message_id"], timezone.now())
        else:
            with timezone.override(account.zone):
                receipt = messages.receipt(item.intake)
            telegram.edit(account.chat_id, item.message_id, *receipt)
            claimed.filter(
                intake__revision=item.intake.revision, intake__status=item.intake.status
            ).update(state=Reminder.State.FINISHED)
    except telegram.TelegramError as error:
        logger.warning("Telegram reminder %s: %s", pk, error)
        if error.status == 403:
            set_enabled(account, False, blocked=True)
        if error.status in (400, 401, 403, 404) or item.attempts >= MAX_ATTEMPTS:
            claimed.update(state=Reminder.State.FAILED)
            return
        delay = max(error.retry_after, 15 * 2 ** (item.attempts - 1))
        retry_at = timezone.now() + timedelta(seconds=delay)
        if item.state == Reminder.State.PENDING and (
            retry_at > item.due_at + GRACE or not actionable(item.intake, retry_at)
        ):
            claimed.update(state=Reminder.State.FAILED)
        else:
            claimed.update(next_try=retry_at)


def dispatch(limit=50, *, maintenance=True):
    now = timezone.now()
    if not telegram.configured():
        return
    enqueue(now)
    for pk in list(ready(now).values_list("pk", flat=True)[:limit]):
        deliver(pk)
    if maintenance:
        digests.dispatch(now, limit)
        with transaction.atomic():
            Pairing.objects.filter(expires_at__lte=now).delete()
            BotUpdate.objects.filter(received_at__lt=now - timedelta(days=2)).delete()
            recover(now)
