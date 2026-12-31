from django.core.management.base import BaseCommand
from django.utils import timezone

from treatment.models import Intake
from treatment.services.schedule import recorded_time_error


class Command(BaseCommand):
    help = "Проверить время выполненных приёмов, включая удалённые курсы, без изменения данных."

    def handle(self, *args, **options):
        now = timezone.now()
        rows = (
            Intake.objects.filter(status=Intake.Status.TAKEN)
            .select_related("prescription__course__pet")
            .order_by("pk")
        )
        checked = problems = 0
        for row in rows.iterator():
            checked += 1
            if reason := recorded_time_error(row, now):
                problems += 1
                if options["verbosity"]:
                    actual = timezone.localtime(row.actual_at) if row.actual_at else "—"
                    self.stdout.write(
                        f"Приём №{row.pk}, питомец №{row.prescription.course.pet_id}, "
                        f"план {timezone.localtime(row.planned_at)}, факт {actual}. {reason}"
                    )
        self.stdout.write(f"Проверено отметок — {checked}. Требуют проверки — {problems}.")
