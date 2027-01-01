from django.urls import reverse


def release_fields(item):
    strength = item.display_strength.strip()
    return [
        item.form.strip(),
        f"Дозировка выпуска — {strength}" if strength else "",
    ]


def card_details(item):
    fields = release_fields(item)
    number = item.number.strip()
    if number:
        fields.append(f"Рег. номер {number}")
    if not number or item.shared_number:
        fields.extend([item.package.strip(), item.producer.strip()])
    return [value for value in fields if value]


def summary(item, species, *, shared_number=False):
    fields = release_fields(item)
    if not item.number.strip() or shared_number:
        fields.append(item.package.strip())
    fields.extend([item.producer.strip(), item.number.strip(), item.dispensing])
    return {
        "id": item.pk,
        "name": item.name,
        "url": reverse("medication", args=[item.pk]),
        "info": " · ".join(filter(None, fields)),
        "note": item.species_note(species),
        "warning": item.warning,
    }
