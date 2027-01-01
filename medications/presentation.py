from django.core import signing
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


RELEASE_SIGNER = signing.Signer(salt="medications.prescription")


def snapshot(item):
    return {
        "id": item.pk,
        "uuid": str(item.external_uuid),
        "name": item.name,
        "form": item.form,
        "strength": item.strength,
        "package": item.package,
        "producer": item.producer,
        "number": item.number,
        "status": item.status,
        "current": item.is_current,
        "missing": item.missing,
        "expires": str(item.expires or ""),
        "prescription": item.prescription,
        "registry": item.from_registry,
    }


def snapshot_label(data):
    if not data:
        return "Версия выпуска не сохранена"
    values = [
        data[k]
        for k in ("name", "form", "strength", "package", "producer", "number", "status", "expires")
    ]
    values.append(
        {
            True: "Регистрация действует",
            False: "Регистрация приостановлена",
            None: "Статус не подтверждён",
        }[data["current"]]
    )
    if data["missing"]:
        values.append("Нет в реестре")
    values.append({True: "По рецепту", False: "Без рецепта", None: ""}[data["prescription"]])
    return " · ".join(filter(None, values))


def release_change(old, current):
    return f"Карточка изменилась. Выберите препарат заново. Было — {snapshot_label(old)}. Сейчас — {snapshot_label(current) if current else 'карточка удалена'}."


def summary(item, species):
    fields = release_fields(item)
    fields.append(item.package.strip())
    fields.extend([item.producer.strip(), item.number.strip(), item.dispensing])
    return {
        "id": item.pk,
        "version": RELEASE_SIGNER.sign_object(snapshot(item)),
        "name": item.name,
        "url": reverse("medication", args=[item.pk]),
        "info": " · ".join(filter(None, fields)),
        "note": item.species_note(species),
        "warning": item.warning,
    }
