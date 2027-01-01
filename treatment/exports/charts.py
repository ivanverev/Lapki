"""Render the existing Plotly series for paper, without a browser or external API."""

from datetime import datetime
from io import BytesIO
from math import ceil

from django.conf import settings
from PIL import Image, ImageDraw, ImageFont

REGULAR = settings.BASE_DIR / "static/vendor/lapki-450.ttf"
BOLD = settings.BASE_DIR / "static/vendor/lapki-750.ttf"
INK = "#203932"
COLORS = ("#155947", "#b4775e", "#efda94", "#957abf")


def images(charts):
    for key, title in (("statuses", "Наступившие приёмы"), ("weight", "Вес, кг")):
        series = charts.get(key)
        if series:
            yield title, plot(series, key == "statuses")


def plot(series, bars):
    image = Image.new("RGB", (1320, 352), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(REGULAR, 23)
    dates = [datetime.fromisoformat(x) for x in series[0]["x"]]
    values = [trace["y"] for trace in series]
    if bars:
        # Keep each bar distinguishable even for multi-year reports.
        group = ceil(len(dates) / 80)
        if group > 1:
            values = [
                [sum(row[i : i + group]) for i in range(0, len(row), group)] for row in values
            ]
            dates = dates[::group]
        label = "По дням" if group == 1 else f"По {group} дат с приёмами"
        draw.text((10, 4), label, font=font, fill=INK)
        for i, trace in enumerate(series):
            x = 1320 - 242 * (len(series) - i)
            draw.rectangle((x, 10, x + 24, 31), fill=COLORS[i], outline=INK)
            draw.text((x + 36, 4), trace["name"], fill=INK, font=font)
        low, high = 0, max(map(sum, zip(*values)))
        ticks = list(range(0, high + 1, max(1, ceil(high / 4))))
    else:
        low, high = min(values[0]), max(values[0])
        if low == high:
            low, high = max(0, low - 0.1), high + 0.1
        ticks = sorted({round(low + (high - low) * i / 4, 3) for i in range(5)})
    left, right, top, bottom = 134, 1220, 62, 286

    def y(v):
        return bottom - (v - low) / (high - low) * (bottom - top)

    for value in ticks:
        draw.line((left, y(value), right, y(value)), fill="#d4dfda", width=2)
        draw.text(
            (left - 12, y(value)), str(value).replace(".", ","), font=font, anchor="rm", fill=INK
        )

    if bars:
        step = (right - left) / len(dates)
        xs = [left + step * (i + 0.5) for i in range(len(dates))]
        half = min(50, step * 0.34)
        for x, column in zip(xs, zip(*values)):
            total = 0
            for value, color in zip(column, COLORS):
                if value:
                    draw.rectangle(
                        (x - half, y(total + value), x + half, y(total)), fill=color, outline=INK
                    )
                total += value
    else:
        span = dates[-1] - dates[0]
        xs = [left + (right - left) * ((t - dates[0]) / span if span else 0.5) for t in dates]
        points = [(x, y(v)) for x, v in zip(xs, values[0])]
        if len(points) > 1:
            draw.line(points, fill=COLORS[0], width=5)
        for x, pos in points:
            draw.ellipse((x - 6, pos - 6, x + 6, pos + 6), fill=COLORS[0])

    if bars:
        labels = [at.strftime("%d.%m.%y") for at in dates]
    else:
        labels = series[0]["customdata"]
        if labels[0][:10] == labels[-1][:10]:
            labels = [label[11:] for label in labels]
        else:
            labels = [label[:5] + label[10:] for label in labels]
    # Put the offset on a separate line so both occurrences of a folded hour fit.
    last = -200
    gap = 166 if bars else 150
    for i, (x, label) in enumerate(zip(xs, labels)):
        if x - last < gap or (i < len(xs) - 1 and xs[-1] - x < gap):
            continue
        clock, _, offset = label.partition(" UTC")
        draw.text((x, 298 if offset else 314), clock, anchor="mt", fill=INK, font=font)
        if offset:
            draw.text((x, 323), "UTC" + offset, anchor="mt", fill=INK, font=font)
        last = x
    buf = BytesIO()
    image.save(buf, format="PNG")
    buf.seek(0)
    return buf
