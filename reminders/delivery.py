"""Database-backed delivery. Only the short claim step holds a database lock."""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Case, Exists, F, OuterRef, Q, When
from django.utils import timezone

from treatment.models import Intake

from . import digests, messages, telegram
from .accounts import set_enabled
from .models import BotUpdate, DispatchStatus, Pairing, Reminder
from .timing import BUTTON_TTL, GRACE, LEASE, MAX_ATTEMPTS

logger = logging.getLogger(__name__)


def enqueue(now):
    # Join through the pet once, so each row is one (intake, recipient) pair.
    path = "prescription__course__pet__subscriptions"
    rule = "prescription__course__pet__family_rule"
    scheduled = (
        Intake.objects.filter(
            status="planned",
            # A planned intake with history was explicitly unmarked, even if
            # no worker had seen it before. Never start a new delivery cycle.
            revision=0,
            planned_at__range=(now - BUTTON_TTL, now),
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
            active=F(path + "__account__user__is_active"),
        )
        .filter(active=True, subscribed__lte=F("planned_at"), enabled__lte=F("planned_at"))
        .filter(Q(skip_through=None) | Q(planned_at__gt=F("skip_through")))
        .filter(
            Q(planned_at__gte=now - GRACE)
            | Q(backup_id=F("recipient"), rule_start__lte=F("planned_at"))
        )
    )
    known = Reminder.objects.filter(
        subscription_id=OuterRef("recipient"), intake_id=OuterRef("pk"), repeat=False
    )
    candidates = scheduled.filter(~Exists(known)).values(
        "pk", "recipient", "planned_at", "backup_id", "rule_id", "rule_start", "delay"
    )
    # SQLite starts write transactions with BEGIN IMMEDIATE. Stay read-only when idle,
    # then recheck inside the transaction in case a subscription has been removed.
    if not candidates.exists():
        return
    with transaction.atomic():
        jobs = []
        for candidate in candidates[:200]:
            at = candidate["planned_at"]
            rule_id = None
            if candidate["backup_id"] == candidate["recipient"] and candidate["rule_start"] <= at:
                rule_id = candidate["rule_id"]
                at += timedelta(minutes=candidate["delay"])
            jobs.append(
                Reminder(
                    intake_id=candidate["pk"],
                    subscription_id=candidate["recipient"],
                    family_rule_id=rule_id,
                    due_at=at,
                    next_try=at,
                )
            )
        Reminder.objects.bulk_create(jobs, ignore_conflicts=True)


def detailed():
    return Reminder.objects.select_related(
        "subscription__account__user",
        "subscription__access",
        "family_rule__responsible__account__user",
        "family_rule__responsible__access",
        "intake__prescription__course__pet",
        "intake__marked_by",
    )


def has_access(reminder):
    sub = reminder.subscription
    user = sub.account.user
    pet = reminder.intake.prescription.course.pet
    if not user.is_active or sub.pet_id != pet.pk:
        return False
    rule = reminder.family_rule
    if rule:
        primary = rule.responsible
        if (
            rule.pet_id != pet.pk
            or rule.backup_id != sub.pk
            or primary.pet_id != pet.pk
            or not primary.account.user.is_active
        ):
            return False
        if primary.account.user_id != pet.owner_id and (
            not primary.access
            or primary.access.pet_id != pet.pk
            or primary.access.user_id != primary.account.user_id
        ):
            return False
    if user.pk == pet.owner_id:
        return True
    access = sub.access
    return access is not None and access.pet_id == pet.pk and access.user_id == user.pk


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
        intake__status="planned",
        intake__prescription__closed_at=None,
    )
    return Reminder.objects.filter(due_filter(now)).order_by(
        Case(When(timely, then=0), default=1), "next_try", "pk"
    )


@transaction.atomic
def claim_delivery(pk, now):
    item = detailed().select_for_update().filter(due_filter(now), pk=pk).first()
    if not item:
        return None
    account = item.subscription.account
    if not has_access(item) or account.blocked:
        Reminder.objects.filter(pk=pk).update(state=Reminder.State.FINISHED)
        return None
    if item.state == Reminder.State.PENDING and (
        not account.enabled_since
        or account.enabled_since > item.due_at
        or (item.family_rule_id and account.enabled_since > item.intake.planned_at)
        or (
            item.automatic
            and (not account.auto_repeat or account.enabled_since > item.intake.planned_at)
        )
        or not actionable(item.intake, now)
    ):
        Reminder.objects.filter(pk=pk).update(state=Reminder.State.FINISHED)
        return None
    if item.state == Reminder.State.PENDING and item.due_at < now - GRACE:
        # A failed send followed by an outage must still appear in the site's warning.
        state = Reminder.State.FAILED if item.attempts else Reminder.State.FINISHED
        Reminder.objects.filter(pk=pk).update(state=state)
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
            defaults={"automatic": True, "due_at": at, "next_try": at},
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
            if not claimed.exists():
                return
            result = telegram.send(account.chat_id, *messages.card(item))
            record_sent(claimed, item, result["message_id"], timezone.now())
        else:
            telegram.edit(account.chat_id, item.message_id, *messages.receipt(item.intake))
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
            DispatchStatus.objects.update_or_create(
                bot=settings.TELEGRAM_BOT_USERNAME, defaults={"checked_at": timezone.now()}
            )
