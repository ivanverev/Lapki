from xml.sax.saxutils import escape

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, LongTable, Paragraph, SimpleDocTemplate, TableStyle

from pets.zones import zone_name

from .charts import BOLD, INK, REGULAR, images
from .data import MEDICINES, display, schedule_text

GREEN = "#166858"
pdfmetrics.registerFont(TTFont("Lapki", str(REGULAR)))
pdfmetrics.registerFont(TTFont("LapkiBold", str(BOLD)))


pdfmetrics.registerFont(TTFont("Symbols", str(REGULAR.with_name("DejaVuSans.ttf"))))


def pdf_text(value, font):
    main = pdfmetrics.getFont(font).face.charToGlyph
    extra = pdfmetrics.getFont("Symbols").face.charToGlyph
    parts = []
    for char in display(value):
        if char == "\n":
            parts.append("<br/>")
        elif main.get(ord(char)):
            parts.append(escape(char))
        elif ord(char) <= 65535 and extra.get(ord(char)):
            parts.append(f'<font name="Symbols">{escape(char)}</font>')
        else:
            parts.append(f"[U+{ord(char):04X}]")
    return "".join(parts)


def intro(data):
    pet, r = data.pet, data.report
    yield f"{pet.name} · {pet.get_species_display()} · Порода — {pet.breed or 'не указана'}"
    weight = f"{display(data.weight)} кг" if data.weight is not None else "нет данных"
    yield f"Возраст — {r['pet_age'] or 'нет данных'}. Последний вес за период — {weight}."
    if pet.birth_date:
        yield f"Дата рождения — {display(pet.birth_date)}"
    if pet.sex:
        yield f"Пол — {pet.get_sex_display()}"
    if pet.neuter_status:
        yield f"Стерилизация или кастрация — {pet.get_neuter_status_display()}"
    if pet.allergies:
        yield f"Аллергии — {pet.allergies}"
    if pet.chronic_conditions:
        yield f"Хронические заболевания — {pet.chronic_conditions}"
    course = r["course"].title if r["course"] else "Все курсы"
    yield f"{display(r['start'])} – {display(r['end'])} · {course} · Пояс · {data.zone_label}"
    yield data.summary()
    if r["time_warning"]:
        yield r["time_warning"]
    delay = f"{display(r['delay'])} мин" if r["delay"] is not None else "нет данных"
    delta = r["delta"]
    if delta is None:
        change = "Для расчёта изменения веса нужны два замера."
    elif delta == 0:
        change = "Первый и последний замеры веса совпадают."
    else:
        direction = "увеличился" if delta > 0 else "уменьшился"
        change = f"Вес {direction} на {display(abs(delta))} кг."
    yield f"Медиана задержки — {delay}. {change}"


def sections(data):
    yield (
        "Курсы лечения",
        ["Курс", "Начало", "Окончание", "Дней", "Статус"],
        [29, 17, 17, 10, 27],
        [
            (
                f"{c.title}\n{zone_name(c.schedule_zone)}",
                c.start_date,
                c.end_date,
                (c.end_date - c.start_date).days + 1,
                data.course_state(c),
            )
            for c in data.courses.values()
        ],
    )
    yield (
        "Выполнение по препаратам",
        MEDICINES,
        [29, 13, 14, 14, 14, 16],
        list(data.medicines()),
    )
    prescriptions = []
    for rx in data.prescriptions:
        state = rx.state + (" " + display(data.local(rx.closed_at)) if rx.closed_at else "")
        prescriptions.append(
            (
                f"{data.medicine_name(rx)}\n{rx.course.title}",
                rx.dose_text,
                f"{display(rx.start_date)} – {display(rx.end_date)}\n{state}",
                schedule_text(rx),
                rx.directions,
            )
        )
    yield (
        "Назначения",
        ["Препарат и курс", "Доза", "Период", "График", "Указания"],
        [21, 14, 19, 21, 25],
        prescriptions,
    )
    yield (
        "Приёмы",
        ["План", "Препарат и доза", "Статус", "Фактически", "Откл., мин", "Отметка"],
        [15, 23, 16, 15, 11, 20],
        [
            (
                plan,
                f"{med} · {dose}\n{course}",
                state,
                actual,
                delay,
                f"{by}\n{display(at)}"
                + (
                    (("\nИсправлено" if by else "\nОтметка отменена") + f" · правок {rev}")
                    if rev
                    else ""
                ),
            )
            for plan, course, med, dose, state, actual, delay, rev, by, at in data.history()
        ],
    )
    yield (
        "Дневник за период",
        ["Дата", "Вес, кг", "Аппетит", "Активность", "Комментарий", "Автор"],
        [16, 11, 16, 16, 27, 14],
        list(data.notes()),
    )


class ReportTable(LongTable):
    def split(self, availWidth, availHeight):
        # Keep a row intact when the next page has room for it. Split very
        # tall rows near the top, leaving space for the heading and header.
        self.splitInRow = int(availHeight >= A4[1] * 0.75)
        return super().split(availWidth, availHeight)


def pdf_file(data, stream):
    width, height = A4
    doc = SimpleDocTemplate(
        stream,
        pagesize=A4,
        leftMargin=34,
        rightMargin=34,
        topMargin=51,
        bottomMargin=48,
        title="Лапки · Отчёт для ветеринара",
        author="Лапки",
    )

    def frame(canvas, doc):
        canvas.setFillColor(colors.HexColor(GREEN))
        canvas.setFont("LapkiBold", 14)
        canvas.drawString(40, height - 33, "Лапки")
        canvas.setFont("Lapki", 9)
        canvas.drawRightString(width - 40, height - 33, f"Сформирован {display(data.created)}")
        canvas.setStrokeColor(colors.HexColor("#aacbc2"))
        canvas.line(40, height - 42, width - 40, height - 42)
        canvas.drawString(40, 26, f"История лечения · {data.zone_label}")
        canvas.drawRightString(width - 40, 26, f"Страница {doc.page}")

    def style(size, bold=False, color=INK, **options):
        return ParagraphStyle(
            "text",
            fontName="LapkiBold" if bold else "Lapki",
            fontSize=size,
            leading=size * 1.36,
            textColor=colors.HexColor(color),
            **options,
        )

    def para(text, fmt):
        return Paragraph(pdf_text(text, fmt.fontName), fmt)

    heading = style(13, True, GREEN, keepWithNext=True, spaceBefore=11, spaceAfter=6)
    body = style(10, spaceAfter=5)
    header = style(8.5, True, "#ffffff")
    cell = style(8.5)
    story = [para("Отчёт для ветеринара", style(20, True, spaceAfter=8))]
    story.extend(para(line, body) for line in intro(data))
    for title, buf in images(data.report["charts"]):
        story.extend([para(title, heading), Image(buf, width=510, height=136)])
    for title, labels, widths, rows in sections(data):
        story.append(para(title, heading))
        if not rows:
            story.append(para("Нет данных за период.", body))
            continue
        grid = [[para(label, header) for label in labels]]
        grid.extend([para(value, cell) for value in row] for row in rows)
        table = ReportTable(grid, [w * 5.1 for w in widths], repeatRows=1)
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(GREEN)),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    (
                        "ROWBACKGROUNDS",
                        (0, 1),
                        (-1, -1),
                        [colors.white, colors.HexColor("#f1f6f5")],
                    ),
                    ("LINEBELOW", (0, 1), (-1, -1), 0.4, colors.HexColor("#cedbd8")),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ]
            )
        )
        story.append(table)
    doc.build(story, onFirstPage=frame, onLaterPages=frame)


def docx_file(data, stream):
    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Mm(210), Mm(297)
    section.left_margin = section.right_margin = Mm(16)
    section.top_margin = section.bottom_margin = Mm(21)
    section.header.paragraphs[0].text = f"Лапки   /   Сформирован {display(data.created)}"
    section.footer.paragraphs[0].text = f"История лечения · {data.zone_label}"
    doc.core_properties.author = "Лапки"
    doc.core_properties.title = "Отчёт для ветеринара"
    doc.styles["Normal"].font.size = Pt(10)
    for name in ("Title", "Heading 1"):
        doc.styles[name].font.color.rgb = RGBColor.from_string(GREEN[1:])
    doc.add_heading("Отчёт для ветеринара", 0)
    for line in intro(data):
        doc.add_paragraph(display(line))
    for title, buf in images(data.report["charts"]):
        doc.add_heading(title, 1)
        doc.add_picture(buf, width=Mm(172))
    for title, labels, widths, rows in sections(data):
        doc.add_heading(title, 1)
        if not rows:
            doc.add_paragraph("Нет данных за период.")
            continue
        table = doc.add_table(rows=0, cols=len(labels))
        table.style = "Table Grid"
        table.autofit = False
        for column, width in zip(table.columns, widths):
            column.width = Mm(width * 1.76)
        for i, values in enumerate([labels, *rows]):
            row = table.add_row()
            if not i:
                row._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
            for cell, value in zip(row.cells, values):
                paragraph = cell.paragraphs[0]
                paragraph.paragraph_format.space_after = Pt(3)
                run = paragraph.add_run(display(value))
                run.font.size = Pt(9)
                if not i:
                    run.bold = True
                    fill = OxmlElement("w:shd")
                    fill.set(qn("w:fill"), "DDF0E9")
                    cell._tc.get_or_add_tcPr().append(fill)
    doc.save(stream)
