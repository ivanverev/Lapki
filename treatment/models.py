from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from pets.models import Pet
from pets.zones import LEGACY_ZONE, validate_zone

DAYS = list(
    enumerate(["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"])
)


class Course(models.Model):
    schedule_zone = models.CharField(
        "Часовой пояс графика", max_length=64, default=LEGACY_ZONE, validators=[validate_zone]
    )

    @property
    def zone(self):
        return ZoneInfo(self.schedule_zone)

    submission_id = models.UUIDField(null=True, editable=False)
    pet = models.ForeignKey(Pet, on_delete=models.CASCADE, related_name="courses")
    deleted_at = models.DateTimeField("Удалён", null=True, editable=False)
    title = models.CharField("Название курса", max_length=120)
    start_date = models.DateField("Начало")
    end_date = models.DateField("Окончание включительно")

    class Meta:
        ordering = ["-start_date", "title", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["pet", "submission_id"], name="one_course_submission"),
            models.CheckConstraint(condition=Q(end_date__gte=F("start_date")), name="course_dates"),
        ]
        verbose_name = "курс"
        verbose_name_plural = "Курсы"

    @property
    def period_state(self):
        return self.period_state_on(timezone.localdate(timezone=self.zone))

    def period_state_on(self, today):
        if self.start_date > today:
            return "Курс предстоит"
        if self.end_date < today:
            return "Срок курса завершён"
        return "Идёт период курса"

    def __str__(self):
        return f"{self.pet} · {self.title}"


class Prescription(models.Model):
    class Schedule(models.TextChoices):
        DAILY = "daily", "Каждый день"
        ALTERNATE = "alternate", "Через день"
        DAYS = "days", "Каждые N дней"
        HOURS = "hours", "Каждые N часов"
        CYCLE = "cycle", "Дни приёма и перерыва"
        ONCE = "once", "Однократный приём"
        SPLIT = "split", "Будни и выходные"
        WEEKLY = "weekly", "По дням недели"

    schedule = models.CharField(
        "Расписание", choices=Schedule, max_length=10, default=Schedule.WEEKLY
    )
    interval = models.PositiveSmallIntegerField(
        "Интервал", null=True, blank=True, validators=[MinValueValidator(1)]
    )
    active_days = models.PositiveSmallIntegerField(
        "Дней приёма подряд", null=True, blank=True, validators=[MinValueValidator(1)]
    )
    break_days = models.PositiveSmallIntegerField(
        "Дней перерыва", null=True, blank=True, validators=[MinValueValidator(1)]
    )

    submission_id = models.UUIDField(null=True, editable=False)
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="prescriptions")
    medication = models.ForeignKey(
        "medications.Medication",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        verbose_name="Препарат из каталога",
        related_name="prescriptions",
    )
    release_snapshot = models.JSONField(default=dict, editable=False)

    def save(self, *args, **kwargs):
        if self._state.adding and self.medication_id and not self.release_snapshot:
            from medications.presentation import snapshot

            self.release_snapshot = snapshot(self.medication)
        return super().save(*args, **kwargs)

    @property
    def saved_release(self):
        from medications.presentation import snapshot_label

        return snapshot_label(self.release_snapshot) if self.release_snapshot else ""

    medicine_name = models.CharField("Препарат", max_length=512)
    dose_text = models.CharField(
        "Доза с единицей измерения",
        max_length=100,
        help_text="Перепишите дозу из назначения ветеринара.",
    )
    directions = models.TextField("Указания ветеринара", blank=True, max_length=2000)
    start_date = models.DateField("Первый день")
    end_date = models.DateField("Последний день включительно")
    published_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["course", "submission_id"], name="one_prescription_submission"
            ),
            models.CheckConstraint(
                condition=Q(end_date__gte=F("start_date")), name="prescription_dates"
            ),
        ]
        verbose_name = "назначение"
        verbose_name_plural = "Назначения"

    @property
    def times(self):
        grouped = {}
        for slot in self.slots.all():
            grouped.setdefault(slot.local_time, []).append(slot.get_weekday_display())
        labels = {
            self.Schedule.DAYS: f"Интервал в днях — {self.interval}",
            self.Schedule.HOURS: f"Интервал в часах — {self.interval}, начало",
            self.Schedule.CYCLE: f"Дней приёма — {self.active_days}, перерыв — {self.break_days} дн.",
        }
        if self.schedule not in (self.Schedule.WEEKLY, self.Schedule.SPLIT):
            label = labels.get(self.schedule, self.get_schedule_display())
            return [(label, hour) for hour in grouped]
        return [
            ("Каждый день" if len(days) == 7 else ", ".join(days), hour)
            for hour, days in grouped.items()
        ]

    @property
    def state(self):
        return (
            "Закрыто" if self.closed_at else ("Опубликовано" if self.published_at else "Черновик")
        )

    def __str__(self):
        return self.medicine_name


class PrescriptionSlot(models.Model):
    prescription = models.ForeignKey(Prescription, on_delete=models.CASCADE, related_name="slots")
    weekday = models.PositiveSmallIntegerField("День", choices=DAYS)
    local_time = models.TimeField("Время")

    class Meta:
        ordering = ["local_time", "weekday"]
        constraints = [
            models.UniqueConstraint(
                fields=["prescription", "weekday", "local_time"], name="unique_slot"
            ),
            models.CheckConstraint(condition=Q(weekday__lte=6), name="valid_weekday"),
        ]
        verbose_name = "время приёма"
        verbose_name_plural = "Время приёмов"

    def __str__(self):
        return f"{self.get_weekday_display()} {self.local_time:%H:%M}"


class IntakeQuerySet(models.QuerySet):
    """Event rules after restricting the scope to the viewer's pets."""

    def calendar(self):
        return self.filter(
            prescription__published_at__isnull=False, prescription__course__deleted_at=None
        )

    def with_history(self):
        return self.filter(Q(status__in=["taken", "skipped"]) | Q(revision__gt=0))

    def archived(self):
        return self.with_history().filter(prescription__course__deleted_at__isnull=False)

    # close() materializes cancellations. Guard legacy planned rows as well.
    CANCELLED_EVENT = Q(status="cancelled") | Q(
        status="planned", planned_at__gt=F("prescription__closed_at")
    )

    def plan(self):
        return self.calendar().exclude(self.CANCELLED_EVENT)

    def cancelled(self):
        return self.calendar().filter(self.CANCELLED_EVENT)

    def elapsed(self, as_of):
        return self.plan().filter(planned_at__lte=as_of)

    def due(self, as_of):
        return self.elapsed(as_of).filter(status="planned")

    def open_due(self, as_of):
        return self.due(as_of).filter(prescription__closed_at=None)

    def upcoming(self, as_of):
        return self.plan().filter(status="planned", planned_at__gt=as_of)

    def correctable_by(self, user, as_of):
        return self.elapsed(as_of).filter(
            status__in=["taken", "skipped"],
            marked_by__isnull=False,
            marked_at__isnull=False,
            prescription__course__pet__owner=user,
        )


class Intake(models.Model):
    objects = IntakeQuerySet.as_manager()

    class Status(models.TextChoices):
        PLANNED = "planned", "Запланирован"
        TAKEN = "taken", "Выполнен"
        SKIPPED = "skipped", "Пропущен"
        CANCELLED = "cancelled", "Отменён"

    prescription = models.ForeignKey(Prescription, on_delete=models.CASCADE, related_name="intakes")
    planned_at = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=10, choices=Status, default=Status.PLANNED)
    actual_at = models.DateTimeField(null=True, blank=True)
    marked_at = models.DateTimeField(null=True, blank=True)
    marked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True
    )
    revision = models.PositiveIntegerField("Число исправлений", default=0)

    class Meta:
        ordering = ["planned_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["prescription", "planned_at"], name="one_planned_event"
            ),
            models.CheckConstraint(
                condition=(
                    Q(status="taken", actual_at__isnull=False)
                    | (~Q(status="taken") & Q(actual_at__isnull=True))
                ),
                name="actual_only_taken",
            ),
        ]
        verbose_name = "приём"
        verbose_name_plural = "Приёмы"

    @property
    def state(self):
        return self.state_at(timezone.now())

    @property
    def in_calendar(self):
        return (
            self.prescription.published_at is not None and not self.prescription.course.deleted_at
        )

    @property
    def in_archive(self):
        return bool(self.prescription.course.deleted_at) and (
            self.status in (self.Status.TAKEN, self.Status.SKIPPED) or self.revision > 0
        )

    @property
    def cancelled(self):
        if self.status != self.Status.PLANNED:
            return self.status == self.Status.CANCELLED
        closed = self.prescription.closed_at
        return closed is not None and self.planned_at > closed

    @property
    def in_plan(self):
        return self.in_calendar and not self.cancelled

    def counts_at(self, as_of):
        return self.in_plan and self.planned_at <= as_of

    def can_mark_at(self, as_of):
        """The caller must check access to the pet separately."""
        return self.status == self.Status.PLANNED and self.counts_at(as_of)

    def open_due_at(self, as_of):
        return self.can_mark_at(as_of) and self.prescription.closed_at is None

    def state_at(self, as_of):
        if self.cancelled:
            return self.Status.CANCELLED
        if self.status != self.Status.PLANNED:
            return self.status
        return "due" if self.planned_at <= as_of else "upcoming"

    def label_at(self, as_of):
        return STATUS_LABELS[self.state_at(as_of)]

    @property
    def label(self):
        return STATUS_LABELS[self.state]

    def can_correct(self, user, as_of=None):
        return (
            self.status in (self.Status.TAKEN, self.Status.SKIPPED)
            and self.marked_by_id is not None
            and self.marked_at is not None
            and self.counts_at(as_of or timezone.now())
            and self.prescription.course.pet.owner_id == user.pk
        )

    def __str__(self):
        return f"{self.prescription} · {timezone.localtime(self.planned_at):%d.%m %H:%M}"


MARK_CHOICES = [(s.value, s.label) for s in (Intake.Status.TAKEN, Intake.Status.SKIPPED)]


class IntakeCorrection(models.Model):
    intake = models.ForeignKey(Intake, on_delete=models.CASCADE, related_name="corrections")
    previous_status = models.CharField("Было", max_length=10, choices=MARK_CHOICES)
    previous_actual_at = models.DateTimeField("Прежнее время приёма", null=True, blank=True)
    previous_marked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
        verbose_name="Автор прежней отметки",
    )
    previous_marked_at = models.DateTimeField("Время прежней отметки")
    status = models.CharField(
        "Стало", max_length=10, choices=[*MARK_CHOICES, (Intake.Status.PLANNED, "Без отметки")]
    )
    actual_at = models.DateTimeField("Новое время приёма", null=True, blank=True)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name="Кто исправил"
    )
    changed_at = models.DateTimeField("Когда исправлено")
    reason = models.CharField("Причина исправления", max_length=500)

    class Meta:
        ordering = ["-changed_at", "-pk"]
        verbose_name = "исправление отметки"
        verbose_name_plural = "Журнал исправлений"
        constraints = [
            models.CheckConstraint(condition=~Q(reason=""), name="correction_has_reason"),
        ]

    def __str__(self):
        return f"{self.intake} · {self.get_previous_status_display()} → {self.get_status_display()}"


STATUS_LABELS = {
    "due": "Без отметки",
    "upcoming": "Предстоит",
    **{k: v for k, v in Intake.Status.choices if k != "planned"},
}
