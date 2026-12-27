from django.urls import reverse


def summary(item, species):
    strength = f"Дозировка выпуска — {item.strength}" if item.strength else ""
    return {
        "id": item.pk,
        "name": item.name,
        "url": reverse("medication", args=[item.pk]),
        "info": " · ".join(
            filter(None, [item.form, strength, item.producer, item.number, item.dispensing])
        ),
        "note": item.species_note(species),
        "warning": item.warning,
    }
