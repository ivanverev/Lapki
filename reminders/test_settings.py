from pets.models import Pet

from . import accounts
from .models import Pairing, TelegramAccount
from .tests import ReminderTestCase


class SubscriptionWriteTests(ReminderTestCase):
    def test_inaccessible_selection_keeps_previous_subscriptions(self):
        account = self.connect()
        original = account.subscriptions.get()
        new = Pet.objects.create(owner=self.owner, name="Марта", species="cat")
        self.assertFalse(accounts.set_subscriptions(account, [new.pk, self.other_pet.pk]))
        self.assertEqual(account.subscriptions.get(), original)
        self.assertTrue(accounts.set_subscriptions(account, []))
        self.assertFalse(account.subscriptions.exists())

    def test_revoked_access_rolls_back_confirmation_and_keeps_link(self):
        token = accounts.start_pairing(self.family)
        code = accounts.claim(token, 2002, "")
        self.access.delete()
        error = accounts.confirm(self.family, token, code, [self.pet.pk])
        self.assertEqual(error, accounts.PETS_CHANGED)
        self.assertFalse(TelegramAccount.objects.exists())
        self.assertEqual(Pairing.objects.get().attempts, 0)
        self.assertIsNone(accounts.confirm(self.family, token, code, []))
        self.assertFalse(TelegramAccount.objects.get().subscriptions.exists())
