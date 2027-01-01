import csv
from datetime import date, datetime
from io import TextIOWrapper

import xlsxwriter

from pets.zones import zone_name

from .data import HISTORY, MEDICINES, NOTES, schedule_text


def csv_file(data, stream):
    def safe(value):
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    text = TextIOWrapper(stream, encoding="utf-8-sig", newline="")
    writer = csv.writer(text, delimiter=";")
    writer.writerow(
        [
            "Питомец",
            "Тип",
            *HISTORY,
            "Выполнение по препарату, %",
            *NOTES,
            f"Часовой пояс ({data.zone_label})",
        ]
    )
    for row in data.history(with_progress=True, mode="csv"):
        writer.writerow(
            [safe(data.pet.name), "Приём", *map(safe, row), *([""] * len(NOTES)), data.zone_label]
        )
    for row in data.notes(mode="csv"):
        writer.writerow(
            [
                safe(data.pet.name),
                "Дневник",
                *([""] * (len(HISTORY) + 1)),
                *map(safe, row),
                data.zone_label,
            ]
        )
    text.detach()


def xlsx_file(data, stream):
    options = {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False}
    with xlsxwriter.Workbook(stream, options) as book:
        header = book.add_format({"bg_color": "#166858", "font_color": "white", "bold": True})
        date_fmt = book.add_format({"num_format": "dd.mm.yyyy"})
        time_fmt = book.add_format({"num_format": "dd.mm.yyyy hh:mm:ss"})
        wrap = book.add_format({"text_wrap": True, "valign": "top"})

        def sheet(name, headings, widths, rows):
            page = book.add_worksheet(name)
            page.freeze_panes(1, 1)
            page.hide_gridlines(2)
            page.set_tab_color("#166858")
            page.set_row(0, 25)
            for column, width in enumerate(widths):
                page.set_column(column, column, width)
            page.write_row(0, 0, headings, header)
            last = 0
            for last, row in enumerate(rows, 1):
                for col, value in enumerate(row):
                    if isinstance(value, date):
                        fmt = time_fmt if isinstance(value, datetime) else date_fmt
                        if value.year < 1900:
                            page.write_string(last, col, value.isoformat())
                        else:
                            page.write_datetime(last, col, value, fmt)
                    elif isinstance(value, str):
                        page.write_string(last, col, value, wrap)
                    elif value is not None:
                        page.write_number(last, col, value)
            if last:
                page.autofilter(0, 0, last, len(widths) - 1)
            else:
                page.write(1, 0, "Нет данных")
            return last

        sheet("Общая информация", ["Лапки", "Значение"], [37, 58], data.overview())
        sheet(
            "Курсы лечения",
            ["Курс", "С", "По", "Дней", "Статус", "Пояс графика"],
            [38, 17, 17, 14, 28, 32],
            (
                (
                    c.title,
                    c.start_date,
                    c.end_date,
                    (c.end_date - c.start_date).days + 1,
                    data.course_state(c),
                    zone_name(c.schedule_zone),
                )
                for c in data.courses.values()
            ),
        )
        sheet(
            "Медикаменты",
            ["Препарат", "Курс", "Доза", "С", "По", "График", "Указания", "Статус", "Закрыто"],
            [35, 30, 20, 17, 17, 36, 54, 22, 23],
            (
                (
                    data.medicine_name(rx),
                    rx.course.title,
                    rx.dose_text,
                    rx.start_date,
                    rx.end_date,
                    schedule_text(rx),
                    rx.directions,
                    rx.state,
                    data.local(rx.closed_at),
                )
                for rx in data.prescriptions
            ),
        )
        sheet(
            "История приёмов",
            HISTORY + ["План UTC", "Фактически UTC", "Отметка UTC"],
            [34, 28, 33, 24, 21, 34, 23, 19, 23, 34, 24, 24, 24],
            data.history(mode="xlsx"),
        )
        sheet(
            "Дневник",
            NOTES + ["Наблюдение UTC"],
            [34, 15, 21, 21, 54, 22, 24],
            data.notes(mode="xlsx"),
        )
        days = sheet(
            "Статистика",
            ["Дата", "Выполнено", "Пропущено", "Без отметки", "План без отмен", "Проверить время"],
            [18, 19, 19, 19, 23, 24],
            (
                (
                    d["day"],
                    d["taken"],
                    d["skipped"],
                    d["due"],
                    d["taken"] + d["skipped"] + d["due"] + d["invalid"],
                    d["invalid"],
                )
                for d in data.report["daily"]
            ),
        )
        weights = sheet(
            "Вес",
            ["Дата и время (UTC)", "Вес, кг", f"Местное время ({data.zone_label})"],
            [24, 16, 38],
            (
                (data.chart_time(n.observed_at), n.weight_kg, data.local(n.observed_at))
                for n in data.report["notes"]
                if n.weight_kg is not None
            ),
        )
        sheet("По препаратам", MEDICINES, [38, 17, 18, 19, 19, 21], data.medicines())
        charts = book.add_worksheet("Графики")
        charts.hide_gridlines(2)
        if days:
            chart = book.add_chart({"type": "column", "subtype": "stacked"})
            colors = {1: "#166858", 2: "#BB674D", 3: "#E1BD68"}
            if data.report["counts"].get("invalid"):
                colors[5] = "#957ABF"
            for col, color in colors.items():
                chart.add_series(
                    {
                        "name": ["Статистика", 0, col],
                        "categories": ["Статистика", 1, 0, days, 0],
                        "values": ["Статистика", 1, col, days, col],
                        "fill": {"color": color},
                    }
                )
            chart.set_title({"name": "Наступившие приёмы по дням"})
            chart.set_x_axis({"num_format": "dd.mm.yy"})
            chart.set_legend({"position": "bottom"})
            charts.insert_chart("B2", chart)
        else:
            charts.write("B2", "Нет наступивших приёмов.")
        if weights:
            chart = book.add_chart({"type": "scatter", "subtype": "straight_with_markers"})
            chart.add_series(
                {
                    "categories": ["Вес", 1, 0, weights, 0],
                    "values": ["Вес", 1, 1, weights, 1],
                    "line": {"color": "#166858", "width": 2},
                    "marker": {"type": "circle", "size": 6},
                }
            )
            chart.set_x_axis(
                {"name": "Время (UTC)", "num_format": "dd.mm.yy hh:mm", "num_font": {"size": 9}}
            )
            chart.set_title({"name": "Вес, кг"})
            chart.set_legend({"none": True})
            charts.insert_chart("B19", chart)
        else:
            charts.write("B19", "Нет замеров веса.")
