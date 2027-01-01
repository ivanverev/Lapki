import csv
import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, time, timedelta
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import RequestFactory, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from docx import Document
from lxml import etree, html
from pypdfium2 import PdfDocument

from pets.models import Pet, PetAccess

from . import exports, prescriptions, views
from .models import Course, Intake, Prescription
from .services import reporting, schedule

START = date(2025, 1, 6)
END = START + timedelta(days=3)
TIMEOUT = 15
FORMATS = ("report", "print_report", "pdf", "docx", "xlsx", "csv")


def read_sheet(archive, number):
    strings = etree.fromstring(archive.read("xl/sharedStrings.xml"))
    sheet = etree.fromstring(archive.read(f"xl/worksheets/sheet{number}.xml"))
    for row in sheet.findall(".//{*}row")[1:]:
        values = {}
        for cell in row:
            value = cell.findtext("{*}v")
            if cell.get("t") == "s":
                value = strings[int(value)].findtext("{*}t")
            values[cell.get("r")[0]] = value
        yield values


def document_text(extension, body):
    if extension == "pdf":
        with PdfDocument(body) as doc:
            return " ".join(page.get_textpage().get_text_bounded() for page in doc)
    doc = Document(BytesIO(body))
    lines = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        lines.extend(" ".join(cell.text for cell in row.cells) for row in table.rows)
    return "\n".join(lines)


class ReportSnapshotTests(TransactionTestCase):
    def setUp(self):
        # Clone only Django's migrated test DB. SQLite shared memory has different locks.
        folder = self.enterContext(TemporaryDirectory())
        original = connections["default"]
        original.ensure_connection()
        reader = original.copy()
        reader.settings_dict["NAME"] = str(Path(folder) / "report.sqlite3")
        connections["default"] = reader
        self.addCleanup(connections.__setitem__, "default", original)
        self.addCleanup(reader.close)
        reader.ensure_connection()
        original.connection.backup(reader.connection)
        self.assertEqual(reader.transaction_mode, "IMMEDIATE")

        self.owner = get_user_model().objects.create_user("doctor")
        self.pet = Pet.objects.create(owner=self.owner, name="Луна", species="cat")
        self.course = Course.objects.create(
            pet=self.pet, title="Основной", start_date=START, end_date=END
        )
        self.params = {"start_date": START, "end_date": END, "course": self.course.pk}
        self.client.force_login(self.owner)
        for name, hours, taken in (("Альфа", [8, 18], 7), ("Бета", [12], 2)):
            rx = Prescription.objects.create(
                course=self.course,
                medicine_name=name,
                dose_text="1 мл",
                start_date=START,
                end_date=END,
                published_at=schedule.midnight(START),
            )
            for day in range(4):
                for hour in hours:
                    rx.slots.create(weekday=day, local_time=time(hour))
                    at = schedule.midnight(START) + timedelta(days=day, hours=hour)
                    if taken:
                        actual = at + timedelta(minutes=day + 1)
                        rx.intakes.create(
                            planned_at=at,
                            status="taken",
                            actual_at=actual,
                            marked_at=actual,
                            marked_by=self.owner,
                        )
                        taken -= 1
                    elif name == "Альфа":
                        self.pending = rx.intakes.create(planned_at=at)
                    else:
                        rx.intakes.create(
                            planned_at=at, status="skipped", marked_by=self.owner, marked_at=at
                        )
        self.pet.observations.create(
            author=self.owner, observed_at=schedule.midnight(END), weight_kg=4, note="Бодра"
        )

    @contextmanager
    def write_before(self, module, name, change):
        reader = connections["default"]
        ready = Event()
        start = Event()
        original = getattr(module, name)

        def writer():
            db = reader.copy()
            connections["default"] = db
            try:
                db.ensure_connection()
                self.assertIsNot(db.connection, reader.connection)
                self.assertTrue(Path(db.settings_dict["NAME"]).is_file())
                ready.set()
                self.assertTrue(start.wait(TIMEOUT), "Reader did not reach checkpoint")
                change()
            finally:
                db.close()

        def checkpoint(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            start.set()
            future.result(timeout=TIMEOUT)
            return original(*args, **kwargs)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(writer)
            self.assertTrue(ready.wait(TIMEOUT))
            with patch.object(module, name, checkpoint):
                yield
            self.assertTrue(start.is_set())

    def mark(self):
        actual = self.pending.planned_at + timedelta(minutes=30)
        self.assertEqual(schedule.mark(self.pending.pk, self.owner, "taken", actual), 1)

    def delete(self):
        request = RequestFactory().post(
            "/",
            {
                "confirm": "delete",
                "history": "yes",
                "version": schedule.deletion_version(self.course),
            },
        )
        request.user = self.owner
        self.assertEqual(prescriptions.delete_course(request, self.course.pk).status_code, 200)

    def test_mark_between_events_and_totals(self):
        with self.write_before(reporting, "count_by_day", self.mark):
            report = reporting.build_report(self.pet, START, END, self.course)
        self.assertEqual(Intake.objects.filter(status="taken").count(), 10)
        groups = report["by_medicine"]
        self.assertEqual(report["delay"], 2)
        self.assertEqual([d["taken"] for d in report["daily"]], [3, 3, 2, 1])
        self.assertEqual([(m["taken"], m["total"]) for m in groups], [(7, 8), (2, 4)])
        self.assertEqual(
            (report["counts"]["taken"], report["total"], report["percent"]), (9, 12, 75)
        )

    def test_delete_before_csv_reads_prescriptions(self):
        url = reverse("export_report", args=[self.pet.pk, "csv"])
        with self.write_before(exports, "Tables", self.delete):
            response = self.client.get(url, self.params)
        self.assertEqual(response.status_code, 200)
        body = b"".join(response.streaming_content).decode("utf-8-sig")
        events = [r for r in csv.DictReader(StringIO(body), delimiter=";") if r["Тип"] == "Приём"]
        self.assertEqual(len(events), 12)
        self.assertEqual(sum(r["Статус"] == "Выполнен" for r in events), 9)
        self.assertEqual({r["Курс"] for r in events}, {"Основной"})

    def request_report(self, fmt):
        if fmt in ("report", "print_report"):
            url = reverse(fmt, args=[self.pet.pk])
        else:
            url = reverse("export_report", args=[self.pet.pk, fmt])
        return self.client.get(url, self.params)

    def check_content(self, fmt, response, taken):
        self.assertEqual(response.status_code, 200)
        first = taken - 2
        due = 10 - taken
        percent = "75" if taken == 9 else "83,3"
        alpha = "87,5" if taken == 9 else "100"
        body = b"".join(response.streaming_content) if response.streaming else response.content
        if fmt in ("report", "print_report"):
            page = html.fromstring(body.decode())
            stats = page.xpath('//div[@class="stats space"]//strong/text()')
            self.assertEqual(stats, [percent + "%", str(taken), "2", str(due)])
            self.assertIn("Всего 12.", page.text_content())
            if fmt == "report":
                self.assertEqual(
                    page.xpath('//select[@name="course"]/option[@selected]/text()'),
                    ["Луна · Основной"],
                )
            self.assertIn("Бодра", page.text_content())
            self.assertEqual(
                [(p.get("value"), p.get("max")) for p in page.iter("progress")],
                [(str(first), "8"), ("2", "4")],
            )
            series = json.loads(page.get_element_by_id("charts").text)["statuses"]
            self.assertEqual([sum(s["y"]) for s in series], [taken, 2, due])
            events = [
                (badge.getprevious().text.split()[0], badge.text)
                for badge in page.xpath('//span[starts-with(@class,"badge-state ")]')
            ]
        elif fmt in ("pdf", "docx"):
            text = " ".join(document_text(fmt, body).split())
            self.assertIn(f"Выполнено {taken} из 12 наступивших приёмов ({percent}%)", text)
            self.assertIn(f"Альфа 8 {first} 0 {due} {alpha}", text)
            self.assertIn("Бета 4 2 2 0 50", text)
            self.assertIn("Бодра doctor", text)
            events = re.findall(
                r"(\w+) · 1 мл Основной (Выполнен|Пропущен|Без отметки|Отменён|Предстоит)", text
            )
        elif fmt == "xlsx":
            with ZipFile(BytesIO(body)) as archive:
                overview = {r["A"]: r.get("B") for r in read_sheet(archive, 1)}
                self.assertEqual(overview["Выполнено"], str(taken))
                self.assertEqual(overview["Наступило без отменённых"], "12")
                self.assertEqual(overview["Выполнение, %"], percent.replace(",", "."))
                self.assertEqual(next(read_sheet(archive, 5))["E"], "Бодра")
                daily = list(read_sheet(archive, 6))
                self.assertEqual(len(daily), 4)
                self.assertEqual(
                    [sum(int(r[k]) for r in daily) for k in "BCDE"], [taken, 2, due, 12]
                )
                self.assertEqual(
                    [(r["A"], r["B"], r["C"], r["F"]) for r in read_sheet(archive, 8)],
                    [("Альфа", "8", str(first), alpha.replace(",", ".")), ("Бета", "4", "2", "50")],
                )
                events = [(r["C"], r["E"]) for r in read_sheet(archive, 4)]
        else:
            records = list(csv.DictReader(StringIO(body.decode("utf-8-sig")), delimiter=";"))
            self.assertEqual(
                [r["Комментарий"] for r in records if r["Тип"] == "Дневник"], ["Бодра"]
            )
            rows = [r for r in records if r["Тип"] == "Приём"]
            events = [(r["Препарат"], r["Статус"]) for r in rows]
            for row in rows:
                expected = float(alpha.replace(",", ".")) if row["Препарат"] == "Альфа" else 50
                self.assertEqual(float(row["Выполнение по препарату, %"]), expected)
        self.assertEqual(len(events), 12)
        self.assertEqual(
            Counter(events),
            Counter(
                {
                    ("Альфа", "Выполнен"): first,
                    ("Альфа", "Без отметки"): due,
                    ("Бета", "Выполнен"): 2,
                    ("Бета", "Пропущен"): 2,
                }
            ),
        )

    def test_cancelled_csv_uses_existing_group_only_for_catalog_identity(self):
        from uuid import uuid4

        from medications.models import Medication

        item = Medication.objects.create(external_uuid=uuid4(), name="Альфа")
        self.course.prescriptions.filter(medicine_name="Альфа").update(medication=item)
        other = self.pet.courses.create(title="Курс 2", start_date=START, end_date=END)
        for med in (item, None):
            rx = other.prescriptions.create(
                medication=med,
                medicine_name="Альфа",
                dose_text="1 мл",
                start_date=START,
                end_date=END,
                published_at=schedule.midnight(START),
            )
            rx.intakes.create(planned_at=schedule.midnight(START), status="cancelled")
        self.params.pop("course")
        body = b"".join(self.request_report("csv").streaming_content)
        rows = csv.DictReader(StringIO(body.decode("utf-8-sig")), delimiter=";")
        percentages = [r["Выполнение по препарату, %"] for r in rows if r["Курс"] == other.title]
        self.assertCountEqual(percentages, ["87.5", "—"])

    def test_course_with_no_prescriptions(self):
        empty = self.pet.courses.create(title="Пустой курс", start_date=START, end_date=END)
        self.params["course"] = empty.pk
        for ext in ("pdf", "docx", "xlsx"):
            body = b"".join(self.request_report(ext).streaming_content)
            if ext == "xlsx":
                with ZipFile(BytesIO(body)) as archive:
                    self.assertEqual([x["A"] for x in read_sheet(archive, 2)], [empty.title])
            else:
                text = " ".join(document_text(ext, body).split())
                self.assertIn("нет опубликованных назначений", text)
                self.assertIn(empty.title, text)
        self.params["course"] = self.course.pk
        self.pending.revision = 1
        self.pending.save()
        for ext in ("pdf", "docx", "print_report"):
            response = self.request_report(ext)
            if ext == "print_report":
                self.assertContains(response, "Отметка отменена")
            else:
                text = document_text(ext, b"".join(response.streaming_content))
                self.assertIn("Отметка отменена", " ".join(text.split()))

    def test_medical_symbols_survive_pdf(self):
        self.pet.observations.update(note="≥ ≤ ± °C →\nЁж café 🐾")
        text = document_text("pdf", b"".join(self.request_report("pdf").streaming_content))
        for sign in ("≥", "≤", "±", "°C", "→", "Ёж", "café", "[U+1F43E]"):
            self.assertIn(sign, text)

    def test_pdf_diary_fits_short_report_and_can_span_multiple_pages(self):
        def pages():
            with PdfDocument(b"".join(self.request_report("pdf").streaming_content)) as pdf:
                return [p.get_textpage().get_text_range() for p in pdf]

        short = pages()
        self.assertEqual(len(short), 2)
        self.assertIn("Бодра", short[-1])
        self.pet.observations.update(note="Начало\n" + "Строка\n" * 180 + "Конец")
        long = pages()
        self.assertIn("Конец", long[-1])
        self.assertEqual("".join(long).count("Строка"), 180)
        for text in long:
            self.assertLessEqual(text.count("Комментарий"), 1)

    def test_office_structure_and_numeric_chart_sources(self):
        def download(fmt):
            return BytesIO(b"".join(self.request_report(fmt).streaming_content))

        with ZipFile(download("xlsx")) as book:
            self.assertIsNone(book.testzip())
            xml = etree.fromstring(book.read("xl/workbook.xml"))
            self.assertEqual(len(xml.findall(".//{*}sheet")), 9)
            charts = [n for n in book.namelist() if re.fullmatch(r"xl/charts/chart\d+\.xml", n)]
            self.assertEqual(len(charts), 2)
            for name in charts:
                chart = etree.fromstring(book.read(name))
                self.assertTrue(chart.findall(".//{*}title"))
                self.assertTrue(chart.findall(".//{*}numRef/{*}f"))
            for index in (6, 7):
                sheet = etree.fromstring(book.read(f"xl/worksheets/sheet{index}.xml"))
                for ref in ("A2", "B2"):
                    cell = sheet.find(f".//{{*}}c[@r='{ref}']")
                    self.assertEqual(cell.get("t", "n"), "n")
                    self.assertIsNotNone(cell.find("{*}v"))
        document = Document(download("docx"))
        self.assertEqual(len(document.inline_shapes), 2)
        self.assertEqual(len(document.tables), 5)
        for table in document.tables:
            self.assertTrue(table.rows[0]._tr.xpath("./w:trPr/w:tblHeader"))

    def test_all_formats_before_and_after_mark(self):
        for fmt in FORMATS:
            with self.subTest(fmt=fmt):
                Intake.objects.filter(pk=self.pending.pk).update(
                    status="planned", marked_at=None, actual_at=None, marked_by=None
                )
                with self.write_before(reporting, "count_by_day", self.mark):
                    response = self.request_report(fmt)
                self.check_content(fmt, response, 9)
                self.check_content(fmt, self.request_report(fmt), 10)

    def test_deleted_course_after_validation_never_widens_scope(self):
        other = Course.objects.create(pet=self.pet, title="Другой", start_date=START, end_date=END)
        other.prescriptions.create(
            medicine_name="Лишний",
            start_date=START,
            end_date=END,
            published_at=schedule.midnight(START),
        )
        for fmt in FORMATS:
            with self.subTest(fmt=fmt):
                Course.objects.filter(pk=self.course.pk).update(deleted_at=None)
                with self.write_before(views, "get_report_data", self.delete):
                    response = self.request_report(fmt)
                if fmt in ("report", "print_report"):
                    self.assertContains(response, "Курс недоступен")
                    self.assertNotContains(response, "Лишний")
                    self.assertNotContains(response, "Бодра")
                    self.assertNotContains(response, "report-heading")
                else:
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("Курс недоступен", response.json()["error"])
                    self.assertNotIn("Content-Disposition", response)

    def test_family_access_revoked_after_validation(self):
        family = get_user_model().objects.create_user("family")
        access = PetAccess.objects.create(user=family, pet=self.pet)
        self.client.force_login(family)
        with self.write_before(views, "get_report_data", access.delete):
            self.assertEqual(self.request_report("csv").status_code, 404)

    def test_selected_course_must_still_belong_to_visible_pet(self):
        stranger = get_user_model().objects.create_user("stranger")
        other = Pet.objects.create(owner=stranger, name="Чужой", species="dog")

        def reassign():
            Course.objects.filter(pk=self.course.pk).update(pet=other)

        with self.write_before(views, "get_report_data", reassign):
            page = self.request_report("report")
        self.assertContains(page, "Курс недоступен")
        self.assertNotContains(page, "Чужой")
        self.assertNotContains(page, "Альфа")
        self.assertNotContains(page, "report-heading")
        self.assertEqual(self.request_report("csv").status_code, 400)

    def test_complete_snapshot_survives_deletion_without_late_queries(self):
        # Exclude only the independent live reminder count in the navigation bar.
        render = views.render

        def render_page(request, template, context):
            context["due_count"] = 0
            return render(request, template, context)

        def snapshot(*args, **kwargs):
            nonlocal loaded
            with CaptureQueriesContext(connection) as queries:
                data = reporting.get_report_data(*args, **kwargs)
            self.assertEqual(queries[0]["sql"], "BEGIN IMMEDIATE")
            self.assertEqual(queries[-1]["sql"], "COMMIT")
            self.assertFalse(connection.in_atomic_block)
            loaded = True
            return data

        def guard(execute, sql, params, many, context):
            self.assertFalse(loaded, f"Late SQL: {sql}")
            return execute(sql, params, many, context)

        for fmt in FORMATS:
            with self.subTest(fmt=fmt):
                Course.objects.filter(pk=self.course.pk).update(deleted_at=None)
                Intake.objects.filter(pk=self.pending.pk).update(status="planned")
                loaded = False
                with (
                    connection.execute_wrapper(guard),
                    patch.object(views, "render", render_page),
                    patch.object(views, "get_report_data", snapshot),
                    self.write_before(views, "summarize", self.delete),
                ):
                    response = self.request_report(fmt)
                    self.check_content(fmt, response, 9)
                self.assertTrue(loaded)

    def test_cutoff_applies_to_timeline_age_and_file_metadata(self):
        cutoff = self.pending.planned_at - timedelta(seconds=1)
        Pet.objects.filter(pk=self.pet.pk).update(name="Звезда", birth_date=END)
        Course.objects.filter(pk=self.course.pk).update(title="Обновлённый")
        with patch.object(timezone, "now", return_value=cutoff):
            data = reporting.get_report_data(self.pet, START, END, self.course)
        with self.assertNumQueries(0), patch.object(timezone, "now", side_effect=AssertionError):
            report = reporting.summarize(data)
            tables = exports.Tables(report)
            self.assertEqual(report["total"], 2)
            self.assertIn("исключены из статистики", report["time_warning"])
            self.assertEqual(report["pet_age"], "0 дней")
            self.assertEqual(report["timeline"][-1][1][-1]["state"], "upcoming")
            self.assertEqual(tables.created, timezone.localtime(cutoff).replace(tzinfo=None))
            self.assertEqual(tables.pet.name, "Звезда")
            self.assertEqual(report["course"].title, "Обновлённый")
            self.assertEqual(list(tables.history())[-1][4], "Предстоит")
            self.assertEqual(report["missed_courses"], [data.course])
            self.assertEqual(str(data.course), "Звезда · Обновлённый")
            for row in data.rows:
                self.assertTrue(row.prescription.times)
                self.assertIs(row.prescription.course.pet, data.pet)
            self.assertEqual(str(data.notes[0].author), "doctor")
