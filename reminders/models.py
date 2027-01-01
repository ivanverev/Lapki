from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver
from django.utils import timezone

from pets.models import Pet, PetAccess, TimePreference
from pets.zones import user_zone
from treatment.models import Intake


class Pairing(models.Model):
    """Short-lived request. Neither the start parameter nor the PIN is stored here."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField(db_index=True)
    chat_id = models.BigIntegerField(null=True)
    username = models.CharField(max_length=64, blank=True)
    code_hash = models.CharField(max_length=64, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        verbose_name = "запрос подключения"
        verbose_name_plural = "Запросы подключения"


class TelegramAccount(models.Model):
    @property
    def zone(self):
        return user_zone(self.user)

    def enabled_through(self, start, deadline):
        if not self.blocked and self.enabled_since and self.enabled_since <= start:
            return True
        return self.enabledperiod_set.filter(started_at__lte=start, ended_at__gt=deadline).exists()

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    chat_id = models.PositiveBigIntegerField(unique=True)
    username = models.CharField(max_length=64, blank=True)
    enabled_since = models.DateTimeField(default=timezone.now, null=True)
    blocked = models.BooleanField(default=False)
    last_test_at = models.DateTimeField(null=True)
    repeat_minutes = models.PositiveSmallIntegerField(
        "Повтор через, мин", default=10, validators=[MinValueValidator(1), MaxValueValidator(719)]
    )
    auto_repeat = models.BooleanField("Автоматически повторять, если нет отметки", default=False)

    morning_time = models.TimeField("Утренний план", null=True, blank=True)
    evening_time = models.TimeField("Вечерняя сводка", null=True, blank=True)
    weekly_time = models.TimeField("Статистика по понедельникам", null=True, blank=True)
    ending_time = models.TimeField("Окончание курса", null=True, blank=True)

    class Meta:
        verbose_name = "аккаунт Telegram"
        verbose_name_plural = "Аккаунты Telegram"

    def __str__(self):
        return f"@{self.username}" if self.username else f"Telegram · {str(self.chat_id)[-4:]}"


class EnabledPeriod(models.Model):
    """Completed intervals. The open interval lives on TelegramAccount."""

    account = models.ForeignKey(TelegramAccount, on_delete=models.CASCADE)
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField()

    class Meta:
        verbose_name = "период работы напоминаний"
        verbose_name_plural = "Периоды работы напоминаний"
        indexes = [models.Index(fields=["account", "ended_at"])]


class Subscription(models.Model):
    account = models.ForeignKey(
        TelegramAccount, on_delete=models.CASCADE, related_name="subscriptions"
    )
    pet = models.ForeignKey(Pet, on_delete=models.CASCADE, related_name="subscriptions")
    # Revoking family access also removes that member's subscription and buttons.
    access = models.ForeignKey(PetAccess, on_delete=models.CASCADE, null=True)
    started_at = models.DateTimeField(default=timezone.now)
    # Keep the cancellation boundary even if the worker has not queued the alert yet.
    skip_through = models.DateTimeField(null=True, editable=False)

    def has_access_to(self, pet):
        user = self.account.user
        if self.pet_id != pet.pk or not user.is_active:
            return False
        return user.pk == pet.owner_id or (
            self.access_id is not None
            and self.access.pet_id == pet.pk
            and self.access.user_id == user.pk
        )

    def unavailable_reason(self, pet):
        if not self.account.user.is_active:
            return "Учётная запись неактивна"
        if not self.has_access_to(pet):
            return "Нет доступа к питомцу"
        if self.account.blocked:
            return "Telegram отклонил отправку, чат заблокирован"
        if not self.account.enabled_since:
            return "Напоминания на паузе"
        return ""

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["account", "pet"], name="one_telegram_subscription")
        ]
        verbose_name = "подписка"
        verbose_name_plural = "Подписки на питомцев"


class FamilyRule(models.Model):
    started_at = models.DateTimeField(default=timezone.now)
    pet = models.OneToOneField(Pet, on_delete=models.CASCADE, related_name="family_rule")
    responsible = models.ForeignKey(
        Subscription, on_delete=models.CASCADE, related_name="+", verbose_name="Ответственный"
    )
    backup = models.ForeignKey(
        Subscription, on_delete=models.CASCADE, related_name="+", verbose_name="Кого предупредить"
    )
    delay_minutes = models.PositiveSmallIntegerField(
        "Задержка, мин", default=30, validators=[MinValueValidator(1), MaxValueValidator(719)]
    )

    @property
    def responsible_issue(self):
        return self.responsible.unavailable_reason(self.pet)

    @property
    def backup_issue(self):
        if not self.responsible.has_access_to(self.pet):
            return "Отправка отменена из-за отсутствия доступа у ответственного"
        return self.backup.unavailable_reason(self.pet)

    class Meta:
        verbose_name = "правило семейных уведомлений"
        verbose_name_plural = "Правила семейных уведомлений"
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(responsible=models.F("backup")), name="different_family_members"
            ),
        ]


class FamilyCancellation(models.Model):
    """Keep only the cause when a cascade removes the rule and its participants."""

    class Reason(models.TextChoices):
        ACCESS = "access", "Отозван семейный доступ"
        SUBSCRIPTION = "subscription", "Один из участников отписался от питомца"
        DISCONNECT = "disconnect", "Один из участников отключил Telegram"

    pet = models.OneToOneField(Pet, on_delete=models.CASCADE, related_name="family_cancellation")
    reason = models.CharField("Причина", max_length=12, choices=Reason)

    class Meta:
        verbose_name = "отмена семейного уведомления"
        verbose_name_plural = "Отмены семейных уведомлений"


class DeliveryRecord(models.Model):
    """Keep send results independent of worker leases and subsequent card edits."""

    class Stop(models.TextChoices):
        PAUSED = "paused", "Напоминания были на паузе"
        BLOCKED = "blocked", "Чат заблокирован"
        CANCELLED = "cancelled", "Отменено"
        EMPTY = "empty", "Нет данных для сводки"

    sent_at = models.DateTimeField(null=True)
    send_errors = models.PositiveSmallIntegerField("Ошибки отправки", null=True, default=0)
    stop_reason = models.CharField("Причина остановки", max_length=10, choices=Stop, blank=True)

    def cancelled(self, account=None, start=None):
        reason = self.Stop.CANCELLED
        if account and account.blocked:
            reason = self.Stop.BLOCKED
        elif account and (not account.enabled_since or account.enabled_since > start):
            reason = self.Stop.PAUSED
        return {"state": Reminder.State.FINISHED, "stop_reason": reason}

    def send_failure(self, status):
        return {
            "send_errors": (self.send_errors or 0) + 1,
            "stop_reason": self.Stop.BLOCKED if status == 403 else "",
        }

    class Meta:
        abstract = True


class Reminder(DeliveryRecord):
    class State(models.TextChoices):
        PENDING = "pending", "В очереди"
        SENT = "sent", "Отправлено"
        FINISHED = "finished", "Завершено"
        FAILED = "failed", "Ошибка"
        EXPIRED = "expired", "Окно отправки истекло"

    subscription = models.ForeignKey(Subscription, on_delete=models.CASCADE)
    intake = models.ForeignKey(Intake, on_delete=models.CASCADE)
    repeat = models.BooleanField(default=False)
    automatic = models.BooleanField(default=False)
    family_rule = models.ForeignKey(FamilyRule, null=True, on_delete=models.SET_NULL)
    # Unlike the rule itself, the original type must survive rule removal.
    family_alert = models.BooleanField("Семейное уведомление", null=True)
    due_at = models.DateTimeField()
    next_try = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    state = models.CharField(max_length=10, choices=State, default=State.PENDING)
    message_id = models.PositiveBigIntegerField(null=True)
    pending_action = models.CharField(max_length=8, blank=True)
    confirm_until = models.DateTimeField(null=True)

    @property
    def notification_type(self):
        family = self.family_alert or self.family_rule_id
        if self.repeat:
            return "Повторное семейное уведомление" if family else "Повторное напоминание"
        if family:
            return "Семейное уведомление"
        if self.family_alert is None:
            return "Напоминание · тип неизвестен"
        return "Напоминание · основное"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["subscription", "intake", "repeat"], name="one_telegram_reminder"
            )
        ]
        indexes = [models.Index(fields=["state", "next_try"])]
        verbose_name = "напоминание"
        verbose_name_plural = "Напоминания"


@receiver(pre_delete, sender=FamilyRule)
def cancel_family_alerts(sender, instance, using, origin, **kwargs):
    # A direct delete (disable or replace) is deliberate. Only report lost channels.
    reason = {
        PetAccess: FamilyCancellation.Reason.ACCESS,
        Subscription: FamilyCancellation.Reason.SUBSCRIPTION,
        TelegramAccount: FamilyCancellation.Reason.DISCONNECT,
    }.get(getattr(origin, "model", type(origin)))
    if reason:
        FamilyCancellation.objects.using(using).update_or_create(
            pet_id=instance.pet_id, defaults={"reason": reason}
        )
    # Otherwise a delayed worker could send an ordinary reminder to the former
    # backup during the 15-minute window, bypassing the cancelled family rule.
    Subscription.objects.using(using).filter(pk=instance.backup_id).update(
        skip_through=timezone.now()
    )
    # Keep sent receipts and deduplication keys if either member unsubscribes.
    alerts = Reminder.objects.using(using).filter(family_rule=instance)
    alerts.filter(family_alert=None).update(family_alert=True)
    alerts.filter(state=Reminder.State.PENDING).update(
        state=Reminder.State.FINISHED, stop_reason=Reminder.Stop.CANCELLED
    )


@receiver(post_save, sender=Intake)
def refresh_receipts(sender, instance, created, raw, using, update_fields, **kwargs):
    """Refresh existing cards on correction, undo and the next mark after undo."""
    if raw or created or not instance.revision or (update_fields and "status" not in update_fields):
        return
    jobs = Reminder.objects.using(using).filter(intake=instance)
    jobs.filter(state=Reminder.State.PENDING, message_id=None).update(
        state=Reminder.State.FINISHED,
        stop_reason=Reminder.Stop.CANCELLED,
        pending_action="",
        confirm_until=None,
    )
    jobs.filter(message_id__isnull=False).update(
        state=Reminder.State.SENT,
        next_try=timezone.now(),
        attempts=0,
        pending_action="",
        confirm_until=None,
    )


class DigestSchedule(models.Model):
    """Effective periods observed by the worker or changed via the site and bot."""

    account = models.ForeignKey(TelegramAccount, on_delete=models.CASCADE)
    kind = models.CharField(max_length=12)
    zone = models.CharField(max_length=64)
    when = models.TimeField()
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["account", "kind"],
                condition=models.Q(ended_at=None),
                name="one_current_digest_schedule",
            )
        ]


@receiver(post_save, sender=TelegramAccount)
@receiver(post_save, sender=TimePreference)
def record_digest_change(sender, instance, raw, update_fields, **kwargs):
    if raw or (
        sender is TelegramAccount
        and update_fields
        and not any(field.endswith("_time") for field in update_fields)
    ):
        return
    from .digests import record_schedule

    account = (
        TelegramAccount.objects.select_related("user__time_preference")
        .filter(user_id=instance.user_id)
        .first()
    )
    if account:
        record_schedule(account, timezone.now())


class Digest(DeliveryRecord):
    """One summary per chat, kind and local day. Contents are built at delivery."""

    account = models.ForeignKey(TelegramAccount, on_delete=models.CASCADE)
    kind = models.CharField(max_length=12)
    day = models.DateField()
    due_at = models.DateTimeField()
    next_try = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    state = models.CharField(
        max_length=10,
        choices=Reminder.State,
        default=Reminder.State.PENDING,
    )

    class Meta:
        verbose_name = "сводка Telegram"
        verbose_name_plural = "Сводки Telegram"
        constraints = [
            models.UniqueConstraint(fields=["account", "kind", "day"], name="one_daily_digest"),
        ]
        indexes = [models.Index(fields=["state", "next_try"])]


class BotUpdate(models.Model):
    """Telegram can redeliver the same update after a timeout."""

    id = models.BigIntegerField(primary_key=True)
    received_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "входящее событие"
        verbose_name_plural = "Входящие события Telegram"


class DispatchStatus(models.Model):
    bot = models.CharField(max_length=32, primary_key=True)
    checked_at = models.DateTimeField("Расписание проверено по", null=True)
    completed_at = models.DateTimeField("Полный проход завершён", null=True)
    last_sent_at = models.DateTimeField("Telegram принял сообщение", null=True)
    # First unverified delivery deadline, independent of the worker heartbeat.
    recovery_from = models.DateTimeField(null=True)
    # Before the first successful run, absence of a job is not proof of an outage.
    history_start = models.DateTimeField(null=True)

    @classmethod
    def record_send(cls, sent_at):
        # A fast poll or a partially failed pass can send before the first full pass.
        status, created = cls.objects.get_or_create(
            bot=settings.TELEGRAM_BOT_USERNAME, defaults={"last_sent_at": sent_at}
        )
        if not created:
            cls.objects.filter(pk=status.pk).filter(
                models.Q(last_sent_at=None) | models.Q(last_sent_at__lt=sent_at)
            ).update(last_sent_at=sent_at)

    class Meta:
        verbose_name = "проверка расписания"
        verbose_name_plural = "Диагностика рассылки"
