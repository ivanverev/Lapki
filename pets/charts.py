from datetime import UTC

from django.utils import timezone

from .zones import offset_hint


def weight_chart(notes):
    points = [
        (
            n.observed_at.astimezone(UTC).isoformat(),
            float(n.weight_kg),
            timezone.localtime(n.observed_at).strftime("%d.%m.%Y %H:%M")
            + offset_hint(n.observed_at),
            timezone.localdate(n.observed_at).isoformat(),
        )
        for n in notes
        if n.weight_kg is not None
    ]
    if not points:
        return {}
    return {
        "weight": [
            {
                "type": "scatter",
                "mode": "lines+markers",
                "name": "Вес",
                "x": [p[0] for p in points],
                "y": [p[1] for p in points],
                "line": {"width": 3},
                "marker": {"size": 9},
                "ids": [p[3] + "/" + str(i) for i, p in enumerate(points)],
                "customdata": [p[2] for p in points],
                "hovertemplate": "%{customdata} · %{y} кг<extra></extra>",
            }
        ]
    }
