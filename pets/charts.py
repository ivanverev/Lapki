from django.utils import timezone

from .zones import offset_hint


def weight_chart(notes):
    points = [
        (
            timezone.localtime(n.observed_at).strftime("%Y-%m-%dT%H:%M:%S"),
            float(n.weight_kg),
            offset_hint(n.observed_at),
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
                "customdata": [p[2] for p in points],
                "hovertemplate": "%{x|%d.%m %H:%M}%{customdata} · %{y} кг<extra></extra>",
            }
        ]
    }
