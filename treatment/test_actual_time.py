from datetime import UTC, date, timedelta
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from lxml import html

from pets import views as pet_views
from pets.models import Pet

from .models import Intake, IntakeCorrection
from .services import schedule
from .services.reporting import build_report

DAY = date(2026, 12, 30)
PLAN = schedule.midnight(DAY) + timedelta(hours=8)
NOW = PLAN + timedelta(hours=4)
BIRTH = date(2025, 3, 1)


class ActualTimeTests(TestCase):
    def setUp(self):
        self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        self.owner = get_user_model().objects.create_user("owner")
        self.client.force_login(self.owner)
        self.pet = Pet.objects.create(
            name="Луна", species="cat", owner=self.owner, birth_date=BIRTH
        )
        self.course = self.pet.courses.create(title="Курс", start_date=DAY, end_date=DAY)
        self.rx = self.course.prescriptions.create(
            medicine_name="А", dose_text="1", start_date=DAY, end_date=DAY, published_at=PLAN
        )
        self.row = self.rx.intakes.create(planned_at=PLAN)
        self.url = reverse("intake", args=[self.row.pk])

    def test_before_birth_cannot_raise_adherence(self):
        page = self.client.post(self.url, {"status": "taken", "actual_at": "2020-03-01T08:00"})
        report = build_report(self.pet, DAY, DAY)
        self.assertEqual((report["counts"]["taken"], report["percent"]), (0, 0))
        self.assertContains(page, "раньше даты рождения")
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "planned")
        self.assertIsNone(self.row.actual_at)

    def test_service_uses_local_birthday_even_when_both_instants_are_on_previous_utc_day(self):
        birthday = schedule.midnight(BIRTH).astimezone(UTC)
        self.row.planned_at = birthday
        self.row.save()
        with timezone.override(UTC):
            with self.assertRaisesMessage(ValidationError, "раньше даты рождения"):
                schedule.mark(self.row.pk, self.owner, "taken", birthday - timedelta(minutes=1))
            self.assertTrue(schedule.mark(self.row.pk, self.owner, "taken", birthday))

    def test_service_checks_status_time_and_future_without_known_birthday(self):
        self.pet.birth_date = None
        self.pet.save()
        for status, actual in (
            ("taken", NOW + timedelta(seconds=1)),
            ("taken", None),
            ("taken", NOW.replace(tzinfo=None)),
            ("skipped", PLAN),
            ("cancelled", None),
        ):
            with self.subTest(status=status, actual=actual), self.assertRaises(ValidationError):
                schedule.mark(self.row.pk, self.owner, status, actual)
        self.assertTrue(schedule.mark(self.row.pk, self.owner, "taken", PLAN))

    def test_midnight_is_only_ten_minutes_apart_in_both_directions(self):
        midnight = schedule.midnight(DAY)
        before, after = midnight - timedelta(minutes=5), midnight + timedelta(minutes=5)
        for plan, actual in [(before, after), (after, before)]:
            row = self.rx.intakes.create(planned_at=plan)
            self.assertTrue(schedule.mark(row.pk, self.owner, "taken", actual))

    def test_exact_day_requires_consent_bound_to_event_user_and_both_times(self):
        earlier = self.rx.intakes.create(planned_at=PLAN - timedelta(days=1))
        with self.assertRaises(schedule.TimeConfirmationRequired):
            schedule.mark(earlier.pk, self.owner, "taken", PLAN)
        actual = PLAN - timedelta(days=1)
        with self.assertRaises(schedule.TimeConfirmationRequired) as raised:
            schedule.mark(self.row.pk, self.owner, "taken", actual)
        token = raised.exception.token
        member = get_user_model().objects.create_user("family")
        self.pet.access.create(user=member)
        other = self.rx.intakes.create(planned_at=PLAN + timedelta(minutes=1))
        for pk, user, at in (
            (self.row.pk, member, actual),
            (self.row.pk, self.owner, actual - timedelta(seconds=1)),
            (other.pk, self.owner, actual),
        ):
            with self.assertRaises(schedule.TimeConfirmationRequired):
                schedule.mark(pk, user, "taken", at, confirmation=token)
        self.row.planned_at += timedelta(hours=1)
        self.row.save()
        with self.assertRaises(schedule.TimeConfirmationRequired):
            schedule.mark(self.row.pk, self.owner, "taken", actual, confirmation=token)
        self.assertFalse(self.rx.intakes.exclude(status="planned").exists())

    def test_unknown_birthday_allows_confirmed_old_time_but_rechecks_new_birth_date(self):
        self.pet.birth_date = None
        self.pet.save()
        post = {"status": "taken", "actual_at": "2020-03-01T08:00"}
        page = self.client.post(self.url, post)
        self.assertContains(page, "30.12.2026 08:00")
        self.assertContains(page, "01.03.2020 08:00")
        checkbox = html.fromstring(page.content).xpath('//input[@name="confirmation"]')[0]
        self.assertNotIn("checked", checkbox.attrib)
        post["confirmation"] = checkbox.get("value")
        self.pet.birth_date = BIRTH
        self.pet.save()
        self.assertContains(self.client.post(self.url, post), "раньше даты рождения")
        self.pet.birth_date = None
        self.pet.save()
        self.assertEqual(self.client.post(self.url, post).status_code, 302)
        self.assertEqual(build_report(self.pet, DAY, DAY)["counts"]["taken"], 1)

    def test_correction_rechecks_values_before_writing_history(self):
        schedule.mark(self.row.pk, self.owner, "skipped")
        edit = reverse("correct_intake", args=[self.row.pk])
        post = {
            "status": "taken",
            "revision": 0,
            "reason": "Ошибка",
            "actual_at": "2020-03-01T08:00",
        }
        self.assertContains(self.client.post(edit, post), "раньше даты рождения")
        post["actual_at"] = "2026-12-28T08:00"
        page = self.client.post(edit, post)
        self.assertContains(page, "28.12.2026 08:00")
        post["confirmation"] = page.context["correction"].confirmation_token
        post["actual_at"] = "2026-12-28T08:01"
        page = self.client.post(edit, post)
        self.assertContains(page, "28.12.2026 08:01")
        self.assertFalse(self.row.corrections.exists())
        post["confirmation"] = page.context["correction"].confirmation_token
        self.assertEqual(self.client.post(edit, post).status_code, 302)
        self.assertEqual(self.row.corrections.get().actual_at, PLAN - timedelta(days=2, minutes=-1))

    def test_service_error_keeps_submitted_form(self):
        with patch("treatment.views.mark", side_effect=ValidationError("Повторите попытку.")):
            page = self.client.post(self.url, {"status": "taken", "actual_at": "2026-12-30T08:03"})
        self.assertContains(page, "Повторите попытку.")
        self.assertContains(page, 'value="2026-12-30T08:03"')

    def test_owner_and_admin_cannot_move_birthday_past_archived_intake(self):
        yesterday = DAY - timedelta(days=1)
        schedule.mark(
            self.row.pk, self.owner, "taken", schedule.midnight(DAY) - timedelta(minutes=1)
        )
        self.course.deleted_at = NOW
        self.course.save()
        edit = reverse("edit_pet", args=[self.pet.pk])
        post = {"name": self.pet.name, "species": self.pet.species, "birth_date": DAY}
        revision = self.client.get(edit).context["form"]["revision"].value()
        page = self.client.post(edit, {**post, "revision": revision})
        self.assertContains(page, "позже первого приёма (29.12.2026)")
        self.client.force_login(get_user_model().objects.create_superuser("admin"))
        url = reverse("admin:pets_pet_change", args=[self.pet.pk])
        version = self.client.get(url).context["adminform"].form["edit_version"].value()
        post.update(owner=self.owner.pk, edit_version=version, _save="Save")
        self.assertContains(self.client.post(url, post), "позже первого приёма")
        self.pet.refresh_from_db()
        self.assertEqual(self.pet.birth_date, BIRTH)
        self.assertEqual(self.client.post(url, {**post, "birth_date": yesterday}).status_code, 302)

    def test_birth_date_rechecked_if_mark_arrives_after_form_validation(self):
        edit = reverse("edit_pet", args=[self.pet.pk])
        post = {
            "name": self.pet.name,
            "species": self.pet.species,
            "birth_date": DAY,
            "revision": self.client.get(edit).context["form"]["revision"].value(),
        }
        original_save = pet_views.save_pet

        def save_after_mark(form, owner):
            schedule.mark(self.row.pk, owner, "taken", PLAN - timedelta(hours=9))
            return original_save(form, owner)

        with patch.object(pet_views, "save_pet", save_after_mark):
            page = self.client.post(edit, post)
        self.assertContains(page, "позже первого приёма")
        self.pet.refresh_from_db()
        self.assertEqual(self.pet.birth_date, BIRTH)
        self.pet.birth_date = DAY
        with self.assertRaises(ValidationError):
            self.pet.save(update_fields=["birth_date"])

    def test_admin_has_no_write_actions_on_marks_or_history(self):
        request = RequestFactory().post("/")
        request.user = get_user_model().objects.create_superuser("admin")
        for model in (Intake, IntakeCorrection):
            model_admin = admin.site.get_model_admin(model)
            self.assertFalse(model_admin.has_add_permission(request))
            self.assertFalse(model_admin.has_change_permission(request))
            self.assertFalse(model_admin.has_delete_permission(request))
            self.assertFalse(model_admin.get_actions(request))
