from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from .models import Medication, folded


class RegistryError(Exception):
    """A safe diagnostic without the source payload."""


def string(value):
    if value is None:
        return ""
    if not isinstance(value, str) or any(c in value for c in ("\x00", "\x1b")):
        raise RegistryError("Ожидался текст в записи реестра.")
    return value.strip()


def obj(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise RegistryError("Неверная структура объекта реестра.")
    return value


def rows(value):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise RegistryError("Неверная структура списка реестра.")
    return value


def label(value):
    return string(value if isinstance(value, str) else obj(value).get("name"))


def names(items, field):
    values = (label(item.get(field) or item) for item in rows(items))
    return list(dict.fromkeys(value for value in values if value))


def parse_date(value, *, timestamp=False):
    if not (raw := string(value)):
        return None
    try:
        if timestamp:
            # The source supplies a wall time with no offset. Assume Moscow.
            return datetime.strptime(raw, "%d.%m.%Y %H:%M:%S").replace(
                tzinfo=ZoneInfo("Europe/Moscow")
            )
        return datetime.strptime(raw, "%d.%m.%Y").date()
    except ValueError as exc:
        raise RegistryError("Неизвестный формат даты в реестре.") from exc


def instruction(item):
    file = obj(item.get("file"))
    return {
        "name": label(file) or label(item),
        "language": label(item.get("language")),
        "date": string(item.get("docDate")),
    }


def package_layouts(product):
    # A registry entry may contain several sizes, and also PDF documents.
    ids, documents = [], []
    for field in ("secondaryLayoutList", "layoutList"):
        entries = product.get(field, [] if field == "layoutList" else None)
        if not isinstance(entries, list):
            raise RegistryError(f"Отсутствует или повреждён список макетов {field}.")
        for layout in rows(entries):
            file = obj(layout.get("file"))
            name = string(file.get("name")).lower()
            if not name or not file.get("id"):
                raise RegistryError("Повреждён файл макета.")
            if not name.endswith((".jpg", ".jpeg", ".png", ".webp", ".pdf")):
                continue
            try:
                target = documents if name.endswith(".pdf") else ids
                target.append(str(UUID(str(file.get("id")))))
            except ValueError as exc:
                raise RegistryError("Неверный ID макета.") from exc
    return list(dict.fromkeys(ids + documents))


def country_name(product):
    country = product.get("originCountry")
    if label(country):
        return label(country)
    guid = obj(country).get("guid")
    if guid:
        # Only resolve the same country identifier, never infer origin from an address.
        for producer in rows(product.get("producerList")):
            entity = obj(obj(producer.get("address")).get("businessEntity"))
            business = obj(entity.get("businessEntity"))
            other = obj(obj(business.get("juridicalAddress")).get("country"))
            if other.get("guid") == guid and label(other):
                return label(other)
    return ""


def current(status):
    key = folded(status)
    if key in {
        "отменена",
        "отменено",
        "аннулировано",
        "отменена регистрация",
        "регистрация отменена",
        "регистрация приостановлена",
        "приостановлено",
        "отмена государственной регистрации",
        "государственная регистрация отменена",
    }:
        return False
    if key in {
        "зарегистрировано",
        "действует",
        "зарегистрировано / внесено в реестр",
        "подтверждена государственная регистрация / внесено в реестр",
        "изменения внесены / внесено в реестр",
        "регистрация признана / внесено в реестр",
        "подтверждено приведение досье в соответствие / внесено в реестр",
    }:
        return True
    return None


TEXT_FIELDS = {
    "chemical_name": "chemicalName",
    "form": "form",
    "strength": "dosage",
    "composition": "composition",
    "package": "consumerPackageSize",
    "indications": "purpose",
    "contraindications": "contraindication",
    "side_effects": "sideEffect",
    "shelf_life": "periodOfValidity",
    "storage": "storageCondition",
    "sales": "salesCondition",
}


def normalize(entry):
    entry = obj(entry)
    product = obj(entry.get("product"))
    name = string(product.get("name"))
    if not name or len(name) > 512:
        raise RegistryError("Отсутствует или слишком длинное торговое наименование.")
    try:
        uid = UUID(string(entry.get("uuid")))
        card = UUID(string(entry["id"])) if entry.get("id") else None
    except ValueError as exc:
        raise RegistryError("Недействительный идентификатор записи.") from exc
    prescription = product.get("prescriptionDrug")
    if prescription is not None and not isinstance(prescription, bool):
        raise RegistryError("Неверный признак рецептурного отпуска.")
    status = label(entry.get("registryStatus"))
    # regCertNumberConcat is a boolean, not the certificate number.
    number = string(entry.get("seriesAndRegNumber")) or string(entry.get("regNumber"))
    item = Medication(
        external_uuid=uid,
        source_id=card,
        name=name,
        substances="; ".join(names(product.get("activeSubstanceList"), "activeSubstance")),
        species=names(product.get("animalSpeciesList"), "animalSpecies"),
        producer="; ".join(names(product.get("producerList"), "producer")),
        country=country_name(product),
        group=label(product.get("pharmGroup")),
        prescription=prescription,
        number=number,
        status=status,
        is_current=current(status),
        registered=parse_date(entry.get("startValidityDate")),
        expires=parse_date(entry.get("endValidityDate")),
        updated_at=parse_date(entry.get("updateDate"), timestamp=True),
        instructions=[instruction(row) for row in rows(product.get("instructionList"))],
        layouts=package_layouts(product),
        **{field: string(product.get(key)) for field, key in TEXT_FIELDS.items()},
    )
    item.prepare_search()
    return item
