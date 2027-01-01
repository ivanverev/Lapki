import socket
import subprocess
import sys
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, LiveServerTestCase, SimpleTestCase, TestCase, override_settings
from django.urls import include, path

from start import has_personal_database, main

from .demo import NAMES, demo_login
from .models import Course, Intake
from .services.reporting import build_report

urlpatterns = [path("local/", demo_login), path("", include("config.urls"))]


class LauncherTests(SimpleTestCase):
    def test_dependency_error_explains_how_to_retry(self):
        with (
            patch("start.ENV", Path(sys.prefix)),
            patch("start.dependencies_ready", return_value=False),
            patch("start.subprocess.run", side_effect=subprocess.CalledProcessError(1, "pip")),
            patch("sys.argv", ["start.py"]),
            patch("sys.stderr", new_callable=StringIO) as errors,
            self.assertRaises(SystemExit),
        ):
            main()
        self.assertIn("установить зависимости", errors.getvalue())

    @override_settings(DEBUG=True)
    def test_other_server_does_not_trigger_migrations(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            with (
                patch.dict("os.environ"),
                patch("start.ENV", Path(sys.prefix)),
                patch("start.dependencies_ready", return_value=True),
                patch("start.running_here", return_value=False),
                patch("start.subprocess.run"),
                patch("django.setup"),
                patch("django.core.management.call_command") as command,
                patch("sys.argv", ["start.py", "--demo", "--port", str(server.getsockname()[1])]),
                patch("sys.stderr", new_callable=StringIO) as errors,
                self.assertRaises(SystemExit),
            ):
                main()
            command.assert_not_called()
            self.assertIn("--port", errors.getvalue())

    def test_only_a_nonempty_personal_database_changes_the_default_mode(self):
        with TemporaryDirectory() as tmp, patch("start.ROOT", Path(tmp)):
            database = Path(tmp) / "db.sqlite3"
            self.assertFalse(has_personal_database())
            database.touch()
            self.assertFalse(has_personal_database())
            database.write_bytes(b"existing database")
            self.assertTrue(has_personal_database())
            self.assertEqual(database.read_bytes(), b"existing database")


@override_settings(ROOT_URLCONF=__name__, LOCAL_DEMO=True, DEBUG=True)
class LocalDemoTests(TestCase):
    def setUp(self):
        self.output = StringIO()
        with patch("treatment.management.commands.seed_demo.secrets") as generator:
            call_command("seed_demo", stdout=self.output)
            generator.token_urlsafe.assert_not_called()

    def test_repeat_start_and_role_selection(self):
        before = list(Intake.objects.values_list("pk", "planned_at"))
        call_command("seed_demo", stdout=self.output)
        self.assertEqual(len(before), 15)
        self.assertEqual(before, list(Intake.objects.values_list("pk", "planned_at")))
        for name in NAMES:
            self.assertNotIn(name, self.output.getvalue())
            user = get_user_model().objects.get(username=name)
            self.assertFalse(user.has_usable_password())
            client = Client()
            self.assertContains(client.get("/local/"), f'value="{name}"')
            self.assertRedirects(client.post("/local/", {"role": name}), "/")
            self.assertEqual(int(client.session["_auth_user_id"]), user.pk)

    def test_only_local_demo_roles_can_use_the_shortcut(self):
        params = {"role": NAMES[0]}
        for flag in ({"DEBUG": False}, {"LOCAL_DEMO": False}):
            with self.settings(**flag):
                self.assertEqual(self.client.post("/local/", params).status_code, 404)
        external = self.client.post("/local/", params, REMOTE_ADDR="192.0.2.1")
        self.assertEqual(external.status_code, 404)
        self.assertEqual(self.client.post("/local/", {"role": "admin"}).status_code, 404)
        self.assertEqual(Client(enforce_csrf_checks=True).post("/local/", params).status_code, 403)
        user = get_user_model().objects.get(username=NAMES[0])
        for fields in (
            {"first_name": ""},
            {"is_staff": True},
            {"is_superuser": True},
            {"is_active": False},
            {"password": "unrecognized-hash"},
        ):
            with self.subTest(fields=fields):
                get_user_model().objects.filter(pk=user.pk).update(**fields)
                self.assertEqual(self.client.post("/local/", params).status_code, 404)
                self.assertNotIn("_auth_user_id", self.client.session)
                user.save()

    def test_personal_login_has_no_role_selector(self):
        response = self.client.post("/login/", {"role": NAMES[0]})
        self.assertContains(response, 'name="password"')
        self.assertNotContains(response, 'name="role"')
        self.assertNotIn("_auth_user_id", self.client.session)


@override_settings(ROOT_URLCONF=__name__, LOCAL_DEMO=True, DEBUG=True)
class DemoReportTests(TestCase):
    def test_reference_period_survives_restart_and_role_switch(self):
        zone = ZoneInfo("Asia/Yekaterinburg")
        now = datetime(2027, 1, 20, 20, 30, tzinfo=zone)
        with patch("django.utils.timezone.now", return_value=now):
            call_command("seed_demo", verbosity=0)
        with patch("django.utils.timezone.now", return_value=now + timedelta(days=2)):
            call_command("seed_demo", verbosity=0)
            course = Course.objects.get()
            end = now.date()
            self.assertEqual(course.start_date, end - timedelta(days=3))
            report = build_report(course.pet, course.start_date, end, course)
            self.assertEqual(report["counts"], {"taken": 9, "skipped": 2, "due": 1})
            self.assertEqual(report["percent"], 75)
            for role in NAMES:
                client = Client()
                self.assertEqual(client.post("/local/", {"role": role}).status_code, 302)
                url = f"/pets/{course.pet_id}/report/"
                params = {"start_date": course.start_date, "end_date": end, "course": course.pk}
                self.assertContains(client.get(url, params), "75%")
                csv = client.get(url + "download/csv/", params)
                self.assertEqual(csv.status_code, 200)
                self.assertIn("Препарат А", b"".join(csv.streaming_content).decode())


@override_settings(DEBUG=True, LOCAL_DEMO=False)
class InstanceTests(LiveServerTestCase):
    host = "127.0.0.1"

    def test_only_same_copy_and_mode_are_reused(self):
        from start import running_here

        self.assertTrue(running_here(self.server_thread.port, False))
        self.assertFalse(running_here(self.server_thread.port, True))
        with TemporaryDirectory() as restored, patch("start.ROOT", Path(restored)):
            self.assertFalse(running_here(self.server_thread.port, False))
