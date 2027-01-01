from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError

from .tests import ReminderTestCase


class FamilyStatusTests(ReminderTestCase):
    def test_access_and_unverified_backup(self):
        for text in ("Доступ есть", "Доступ отсутствует или отозван"):
            out = StringIO()
            call_command("family_status", pet=self.pet.pk, user=self.family.pk, stdout=out)
            self.assertIn(text, out.getvalue())
            self.assertIn("не проверена", out.getvalue())
            self.assertIn("полнота не подтверждена", out.getvalue())
            if self.access.pk:
                self.access.delete()
        self.api.assert_not_called()
        with self.assertRaises(CommandError):
            call_command("family_status", pet=self.pet.pk)
