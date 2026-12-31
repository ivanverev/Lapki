from datetime import timedelta
from unittest.mock import patch

from treatment.models import Intake
from treatment.services import schedule

from . import accounts, delivery
from .models import DispatchStatus, FamilyRule, Reminder
from .tests import AT, ReminderTestCase


class RecoveryTests(ReminderTestCase):
    def before_outage(self):
        account = self.connect()
        self.clock.return_value = AT - timedelta(minutes=1)
        delivery.dispatch()
        return account

    def test_resume_after_sixteen_minutes(self):
        self.before_outage()
        self.clock.return_value = AT + timedelta(minutes=16)
        delivery.dispatch()
        delivery.dispatch()
        self.api.assert_not_called()
        self.assertEqual(Reminder.objects.count(), 1)
        job = Reminder.objects.get()
        self.assertEqual(job.state, "expired")
        self.assertEqual(job.due_at, AT)
        self.assertIsNone(job.sent_at)
        self.assertEqual(job.attempts, 0)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "planned")

    def test_deadline_is_inclusive_to_the_second(self):
        self.before_outage()
        for seconds, state in [(899, "sent"), (900, "sent"), (901, "expired")]:
            with self.subTest(seconds=seconds):
                self.clock.return_value = AT + timedelta(seconds=seconds)
                delivery.dispatch()
                self.assertEqual(Reminder.objects.get().state, state)
                self.assertEqual(len(self.received()), int(state == "sent"))
                Reminder.objects.all().delete()
                self.api.reset_mock()

    def test_existing_job_survives_first_run_and_button_timeout(self):
        self.connect()
        delivery.enqueue(AT)
        pk = Reminder.objects.get().pk
        self.clock.return_value = AT + timedelta(hours=13)
        delivery.dispatch()
        self.assertEqual(Reminder.objects.get().pk, pk)
        self.assertEqual(Reminder.objects.get().state, "expired")
        self.api.assert_not_called()

    def test_pause_during_outage_keeps_prior_miss_but_excludes_paused_intake(self):
        account = self.before_outage()
        self.clock.return_value = AT + timedelta(hours=1)
        accounts.set_enabled(account, False)
        self.clock.return_value = AT + timedelta(hours=9)
        accounts.set_enabled(account, True)
        delivery.dispatch()
        self.assertEqual(Reminder.objects.get().due_at, AT)
        self.api.assert_not_called()

    def test_pause_before_due_then_resume_does_not_create_a_miss(self):
        account = self.before_outage()
        accounts.set_enabled(account, False)
        self.clock.return_value = AT + timedelta(minutes=1)
        accounts.set_enabled(account, True)
        self.clock.return_value += timedelta(minutes=16)
        delivery.dispatch()
        self.assertFalse(Reminder.objects.exists())

    def test_late_subscription_and_late_family_access(self):
        account = self.before_outage()
        account.subscriptions.update(started_at=AT + timedelta(seconds=1))
        self.connect(family=True)
        self.access.created_at = AT + timedelta(seconds=1)
        self.access.save(update_fields=["created_at"])
        self.clock.return_value = AT + timedelta(minutes=16)
        delivery.dispatch()
        self.assertFalse(Reminder.objects.exists())

    def test_closed_prescription_and_completed_intake_are_excluded(self):
        self.before_outage()
        self.clock.return_value = AT + timedelta(minutes=2)
        schedule.mark(self.row.pk, self.owner, "taken", AT)
        self.clock.return_value += timedelta(minutes=15)
        delivery.dispatch()
        self.assertFalse(Reminder.objects.exists())
        self.clock.return_value = AT + timedelta(hours=8, minutes=1)
        schedule.close(self.rx.pk)
        self.clock.return_value += timedelta(minutes=16)
        delivery.dispatch()
        self.assertFalse(Reminder.objects.exists())
        self.api.assert_not_called()

    def test_unqueued_backup_uses_its_own_deadline(self):
        primary = self.before_outage()
        backup = self.connect(family=True)
        FamilyRule.objects.create(
            pet=self.pet,
            responsible=primary.subscriptions.get(),
            backup=backup.subscriptions.get(),
            started_at=self.clock.return_value,
            delay_minutes=30,
        )
        self.clock.return_value = AT + timedelta(minutes=46)
        delivery.dispatch()
        self.api.assert_not_called()
        self.assertCountEqual(
            Reminder.objects.filter(state="expired").values_list("due_at", flat=True),
            [AT, AT + timedelta(minutes=30)],
        )

    def test_repeat_window_starts_at_repeat_time(self):
        account = self.connect()
        accounts.set_repeat(account, 30, True)
        delivery.dispatch()
        self.clock.return_value = AT + timedelta(minutes=16)
        delivery.dispatch()
        self.assertEqual(Reminder.objects.get(repeat=True).state, "pending")
        self.clock.return_value = AT + timedelta(minutes=45, seconds=1)
        delivery.dispatch()
        self.assertEqual(Reminder.objects.get(repeat=True).state, "expired")
        self.assertEqual(len(self.received()), 1)

    @patch.object(delivery, "BATCH_SIZE", 1)
    def test_recovery_resumes_at_same_deadline_and_prioritizes_live_jobs(self):
        self.before_outage()
        self.connect(family=True)
        self.clock.return_value = AT + timedelta(hours=8)
        delivery.dispatch()
        self.assertEqual(len(self.received()), 1)
        self.assertEqual(Reminder.objects.filter(state="expired").count(), 1)
        delivery.dispatch()
        delivery.dispatch()
        self.assertEqual(len(self.received()), 2)
        self.assertEqual(Reminder.objects.filter(state="expired").count(), 2)

    def test_long_gap_resumes_after_rollback_and_covers_days_beyond_button_ttl(self):
        self.before_outage()
        later = AT + timedelta(days=1, hours=2)
        Intake.objects.create(prescription=self.rx, planned_at=later)
        self.clock.return_value = AT + timedelta(days=2, hours=4)
        before = DispatchStatus.objects.get().checked_at
        with (
            patch.object(DispatchStatus, "save", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            delivery.dispatch()
        self.assertFalse(Reminder.objects.exists())
        self.assertEqual(DispatchStatus.objects.get().checked_at, before)
        delivery.dispatch()
        self.assertEqual(DispatchStatus.objects.get().recovery_from, before + timedelta(days=1))
        self.assertEqual(Reminder.objects.filter(state="expired").count(), 2)
        delivery.dispatch()
        delivery.dispatch()
        self.assertEqual(Reminder.objects.filter(state="expired").count(), 3)
        self.assertEqual(DispatchStatus.objects.get().recovery_from, self.clock.return_value)
        self.api.assert_not_called()
