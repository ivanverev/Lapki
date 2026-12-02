from django.utils import timezone


def weight_chart(notes):
    points = [
        (timezone.localtime(n.observed_at).strftime("%Y-%m-%dT%H:%M:%S"), float(n.weight_kg))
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
                "line": {"color": "#197965", "width": 3},
                "marker": {"size": 9},
                "hovertemplate": "%{x|%d.%m %H:%M} · %{y} кг<extra></extra>",
            }
        ]
    }
