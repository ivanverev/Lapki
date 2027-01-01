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
from .photos import photo_for, save_thumbnail, signature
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

    def test_indexed_replacement_and_case(self):
        import json

        from .photos import directory, photo_index

        self.enterContext(self.settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        fields = {
            "name": "Пример",
            "producer": "Завод",
            "form": "гель",
            "strength": "5 мг",
            "package": "2 г",
        }
        item = Medication.objects.create(external_uuid=uuid4(), **fields)
        old = save_thumbnail(b"old")
        manual = {
            "record": signature(item),
            "kind": "pack",
            "digest": old,
            "source": "https://example.org/a",
        }
        (directory() / "index.json").write_text(json.dumps({item.external_uuid.hex: manual}))
        fields["name"] = "ПРИМЕР"
        entry = CatalogProposal.objects.create(key="two", digest=save_thumbnail(b"new"), **fields)
        with self.assertRaisesRegex(ValueError, "уже есть"):
            decide(entry.pk, "publish")
        with self.assertRaisesRegex(ValueError, "замену"):
            decide(entry.pk, "link", item.pk)
        first = photo_for(item, photo_index())["url"]
        self.assertEqual(self.client.get(first).content, b"old")
        updated = decide(entry.pk, "link", item.pk, replace=True)
        url = photo_for(updated, photo_index())["url"]
        self.assertContains(self.client.get(reverse("medication", args=[item.pk])), url)
        self.assertEqual(self.client.get(url).content, b"new")
        self.assertEqual(self.client.get(first).status_code, 404)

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

    def test_variant_and_photo_must_be_checked_before_replacement(self):
        self.enterContext(self.settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        self.allow("change_catalogproposal", "change_medication")
        fields = {
            "name": "Пример",
            "producer": "Завод",
            "form": "гель",
            "strength": "10%",
            "package": "100 г",
        }
        item = Medication.objects.create(external_uuid=uuid4(), **fields)
        item.illustration = {
            "record": signature(item),
            "digest": save_thumbnail(b"old"),
            "kind": "pack",
            "contributed": True,
        }
        item.save()
        old_url = photo_for(item, {})["url"]
        data = {"decision": "link", "target": item.pk, "verified": True, "replace": True}
        self.entry.digest = save_thumbnail(b"new")
        for field, value in {
            "name": "Иной",
            "producer": "Другой",
            "form": "мазь",
            "strength": "5%",
            "package": "20 г",
        }.items():
            for key, text in fields.items():
                setattr(self.entry, key, text)
            setattr(self.entry, field, value)
            self.entry.save()
            with self.assertRaisesRegex(ValueError, "Не совпадает"):
                decide(self.entry.pk, "link", item.pk, verified=True, replace=True)
            self.assertContains(self.client.post(self.url, data), "Не совпадает")
            self.entry.refresh_from_db()
            self.assertEqual(self.entry.state, "pending")
            self.assertIsNone(self.entry.medication_id)
            self.assertEqual(self.client.get(old_url).content, b"old")
        for value in ("#####", "20 г, 100 г"):
            self.entry.package = item.package = value
            self.entry.save()
            item.save()
            with self.assertRaisesRegex(ValueError, "Проверьте вариант"):
                decide(self.entry.pk, "link", item.pk, replace=True)
        item.package = "100 г"
        item.save()
        self.entry.package = ""
        self.entry.save()
        self.assertContains(
            self.client.post(self.url, dict(data, verified="")), "Проверьте вариант"
        )
        self.assertContains(
            self.client.post(self.url, dict(data, replace="")), "Подтвердите замену"
        )
        self.entry.package = "100 г"
        self.entry.save()
        self.assertEqual(self.client.post(self.url, dict(data, verified="")).status_code, 302)
        item.refresh_from_db()
        self.assertEqual(self.client.get(old_url).status_code, 404)
        self.assertEqual(self.client.get(photo_for(item, {})["url"]).content, b"new")
        self.assertContains(self.client.post(self.url, data), "уже рассмотрено")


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


class MediaTests(TestCase):
    def test_digest_cache_and_pixel_validation(self):
        from io import BytesIO

        from django.core.management import call_command
        from django.core.management.base import CommandError
        from PIL import Image

        from .photos import directory

        self.enterContext(self.settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        buf = BytesIO()
        Image.effect_noise((90, 90), 80).save(buf, "WEBP")
        data = buf.getvalue()
        item = Medication.objects.create(external_uuid=uuid4(), name="Гель")
        picture = {
            "record": signature(item),
            "kind": "pack",
            "contributed": True,
            "digest": save_thumbnail(data),
        }
        item.illustration = picture
        item.save()
        url = photo_for(item, {})["url"]
        self.client.force_login(get_user_model().objects.create_user("test"))
        self.assertEqual(self.client.get(url).content, data)
        call_command("check_media")
        path = directory() / f"{picture['digest']}.webp"
        path.write_bytes(b"x" * len(data))
        self.assertIsNone(photo_for(item, {}))
        self.assertEqual(self.client.get(url).status_code, 404)
        with self.assertRaises(CommandError):
            call_command("check_media")
        path.unlink()
        with self.assertRaises(CommandError):
            call_command("check_media")
        save_thumbnail(data)
        self.assertEqual(photo_for(item, {})["url"], url)
        broken = data[:28] + b"\xff" * (len(data) - 28)
        with Image.open(BytesIO(broken)) as img:
            img.verify()
        picture["digest"] = save_thumbnail(broken)
        item.save()
        with self.assertRaises(CommandError):
            call_command("check_media")
