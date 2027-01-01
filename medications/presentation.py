from django.urls import reverse


def release_fields(item):
    strength = item.display_strength.strip()
    return [
        item.form.strip(),
        f"Дозировка выпуска — {strength}" if strength else "",
    ]


def card_details(item):
    form, strength = release_fields(item)
    number = item.number.strip()
    # Hide a long value as a whole. A clipped decimal or unit can change the dose.
    fields = [value for value in (form, strength) if value and len(value) <= 58]
    omitted = len(form) > 58
    if number:
        fields.append(f"Рег. номер {number}")
    if not number or item.shared_number:
        for value in (item.package.strip(), item.producer.strip()):
            if len(value) > 42:
                omitted = True
            elif value:
                fields.append(value)
    if len(strength) > 58:
        fields.append("Все дозировки… Открыть карточку")
    elif omitted:
        fields.append("Подробнее… Открыть карточку")
    return fields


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
