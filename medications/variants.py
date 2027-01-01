"""Find other releases of a trade name among the locally available cards."""

import re

from .models import Medication, folded

# Only strip recognizable release descriptions. Keep brand modifiers such as
# «Форте», «Плюс» and the target animal in the name.
FORM = re.compile(
    r"\b(?:таблетки|табс?|капсулы|сироп|мазь|гель|крем|спрей|капли|суспензия|раствор|"
    r"порошок|гранулы|паста|шампунь|настойка|настой|пластины|полоски|эмульсия)\b"
    r"(?: (?:глазные и интраназальные|глазные|глазная|ушные|жевательные|со вкусом мяса)\b)?"
)
ROUTE = re.compile(
    r"\b(?:для (?:инъекций|приема внутрь|(?:пер)?орального применения|наружного применения)"
    r"|жевательные|инъекционный|водорастворимый|оральный)\b"
)
DOSE = re.compile(r"(?<!\w)\d+(?:[.,]\d+)?\s*(?:%|(?:мкг|мг|г)(?:\s*/\s*(?:мл|г))?\b)")
COMPANY = re.compile(
    r"\b(?:общество с ограниченной ответственностью|акционерное общество|ооо|ао)\b"
)


def trade_name(item):
    name = folded(item.name).replace("®", " ").replace("™", " ")
    name = " ".join(name.split())
    base = ROUTE.sub(" ", FORM.sub(" ", DOSE.sub(" ", name)))
    base = " ".join(re.findall(r"\w+|\+", base))
    # These three registry cards use letter codes instead of the release form.
    # Do not strip single letters in general (e.g. «Витамин А» and «Витамин Е»).
    if base in {"гельминтал т", "гельминтал с", "гельминтал к"}:
        return "гельминтал"
    # A bare number may identify a different product. Only treat it as a
    # strength if it is also present in the registry's strength field.
    prefix, _, number = base.rpartition(" ")
    if (
        prefix
        and number.isdigit()
        and re.match(rf"{number}\s*(?:мг|мкг|г|%)", folded(item.strength))
    ):
        base = prefix
    return base or name


def producers(item):
    names = {
        " ".join(re.findall(r"\w+", COMPANY.sub("", folded(value))))
        for value in item.producer.split(";")
    } - {""}
    aliases = {"нвц агроветзащита с п": "авз с п", "нвц авз с п": "авз с п"}
    return {aliases.get(name, name) for name in names}


def substances(item):
    return {folded(value.strip()) for value in item.substances.split(";")} - {""}


def strength_options(item):
    # Multiple amounts can describe one combination product. Only separate
    # simple lists for a single active substance, keeping decimal commas intact.
    if len(substances(item)) != 1:
        return []
    values = re.split(r"(?<=[а-яА-Я%])\s*[,;]\s*", item.strength)
    if len(values) > 1 and all(DOSE.fullmatch(folded(value)) for value in values):
        return values
    return []


def release_key(item):
    name = folded(item.name)
    form = folded(item.form) or " ".join(FORM.findall(name))
    strength = folded(item.display_strength) or " ".join(DOSE.findall(name))
    return "".join(form.split()), "".join(strength.split())


def other_releases(item):
    name = trade_name(item)
    # Narrow the candidates using the existing Cyrillic-aware search data.
    word = max(re.findall(r"\w+", name), key=len, default="")
    if not word:
        return []
    makers, ingredients = producers(item), substances(item)
    current = (release_key(item), folded(item.number), folded(item.package))
    variants = {}
    candidates = (
        Medication.objects.search(word)
        .exclude(pk=item.pk)
        .only(
            "name",
            "form",
            "strength",
            "producer",
            "number",
            "package",
            "substances",
            "from_registry",
            "missing",
            "is_current",
            "expires",
        )
    )
    for candidate in candidates:
        if trade_name(candidate) != name:
            continue
        other_makers = producers(candidate)
        if makers != other_makers and makers.isdisjoint(other_makers):
            continue
        other_ingredients = substances(candidate)
        if ingredients and other_ingredients and ingredients.isdisjoint(other_ingredients):
            continue
        key = (release_key(candidate), folded(candidate.number), folded(candidate.package))
        if key == current or not (any(key[0]) or key[1] or key[2]):
            continue
        if key not in variants or (variants[key].warning and not candidate.warning):
            variants[key] = candidate
    return [variants[key] for key in sorted(variants, key=release_order)]


def release_order(key):
    (form, strength), number, package = key
    amount = re.match(r"\d+(?:[.,]\d+)?", strength)
    return form, float(amount[0].replace(",", ".")) if amount else 0, strength, number, package
