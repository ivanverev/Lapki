from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from uuid import uuid4

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from .models import CatalogProposal, Medication
from .proposals import decide


class DecisionTests(TestCase):
    def setUp(self):
        self.entry = CatalogProposal.objects.create(key="one", name="Пример")
        self.staff = get_user_model().objects.create_user("reader", is_staff=True)
        self.client.force_login(self.staff)
        self.url = reverse("admin:medications_catalogproposal_change", args=[self.entry.pk])
        self.index = reverse("admin:medications_catalogproposal_changelist")

    def allow(self, *names):
        self.staff.user_permissions.add(*Permission.objects.filter(codename__in=names))

    def test_permissions_and_repeat(self):
        self.assertIn(CatalogProposal, admin.site._registry)
        self.assertEqual(self.client.get(self.index).status_code, 403)
        self.allow("view_catalogproposal")
        self.assertContains(self.client.get(self.index), "Пример")
        self.assertNotContains(self.client.get(self.url), "Сохранить решение")
        self.assertEqual(self.client.post(self.url, {"decision": "reject"}).status_code, 403)
        self.allow("change_catalogproposal")
        self.assertContains(self.client.get(self.url), "Сохранить решение")
        self.assertEqual(self.client.post(self.url, {"decision": "publish"}).status_code, 403)
        self.client.post(self.url, {"state": "accepted"})
        self.client.post(
            self.index, {"action": "delete_selected", "_selected_action": self.entry.pk}
        )
        self.assertEqual(self.client.post(self.url, {"decision": "reject"}).status_code, 302)
        self.assertContains(self.client.post(self.url, {"decision": "reject"}), "уже рассмотрено")
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.state, "rejected")
        self.staff.is_staff = False
        self.staff.save()
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_superuser_link(self):
        self.staff.is_superuser = True
        self.staff.save()
        self.assertContains(
            self.client.post(self.url, {"decision": "link", "target": 999}), "Препарат не найден"
        )
        item = Medication.objects.create(external_uuid=uuid4(), name="Пример")
        self.assertEqual(
            self.client.post(self.url, {"decision": "link", "target": item.pk}).status_code, 302
        )
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.medication, item)
        self.assertEqual(self.entry.state, "accepted")


class ConcurrentDecisionTests(TransactionTestCase):
    def test_only_one_decision_wins(self):
        entry = CatalogProposal.objects.create(key="one", name="Пример")
        folder = self.enterContext(TemporaryDirectory())
        path = str(Path(folder) / "decisions.sqlite3")
        snapshot = connection.copy()
        snapshot.settings_dict["NAME"] = path
        snapshot.ensure_connection()
        self.addCleanup(snapshot.close)
        connection.connection.backup(snapshot.connection)
        gate = Barrier(2, timeout=10)

        def resolve(action):
            try:
                worker = connections["default"].copy()
                worker.settings_dict["NAME"] = path
                connections["default"] = worker
                gate.wait()
                decide(entry.pk, action)
                return True
            except ValueError as exc:
                self.assertIn("уже рассмотрено", str(exc))
                return False
            finally:
                connection.close()

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(resolve, ["publish", "reject"]), [True, False])
        with snapshot.cursor() as cursor:
            cursor.execute("SELECT state FROM medications_catalogproposal")
            state = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM medications_medication")
            self.assertEqual(cursor.fetchone()[0], int(state == "accepted"))
