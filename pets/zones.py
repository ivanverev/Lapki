"""Civil time rules shared by HTTP views, schedules and Telegram workers."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, available_timezones

from babel import Locale
from babel.core import get_global
from django import forms
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.utils import timezone
from django.utils.cache import add_never_cache_headers

LEGACY_ZONE = "Asia/Yekaterinburg"
BIRTH_ZONE = ZoneInfo(LEGACY_ZONE)
ZONES = available_timezones() - {"localtime", "Factory"}


def localized_zones():
    ru = Locale.parse("ru")
    aliases = get_global("zone_aliases")
    territories = get_global("zone_territories")
    special = {
        "Etc/UTC": "Всемирное время (UTC)",
        "Etc/GMT": "Время по Гринвичу (GMT)",
        "EST5EDT": "Восточное время США",
        "CST6CDT": "Центральное время США",
        "MST7MDT": "Горное время США",
        "PST8PDT": "Тихоокеанское время США",
    }
    names, choices = {}, []
    for key in ZONES:
        canonical = aliases.get(key, key)
        territory = territories.get(canonical)
        country = ru.territories.get(territory) if territory not in ("001", "ZZ") else None
        if canonical in special:
            city = special[canonical]
        elif canonical.startswith("Etc/GMT"):
            # In IANA Etc/GMT identifiers the sign is reversed.
            hours = -int(canonical.removeprefix("Etc/GMT"))
            city = f"Фиксированное время UTC{hours:+03d}:00"
        else:
            city = ru.time_zones.get(canonical, {}).get("city")
            if not city:
                # The OS may supply a newer IANA zone than the bundled CLDR data.
                city = key.rsplit("/", 1)[-1].replace("_", " ")
        names[key] = city
        label = f"{city} · {country}" if country and city != country else city
        choices.append((key, label))
    choices.sort(
        key=lambda pair: (
            pair[1].casefold().replace("ё", "е"),
            pair[0] != "UTC" and pair[0] in aliases,
            pair[0] != "UTC",
            pair[0],
        )
    )
    return names, choices


ZONE_NAMES, ZONE_CHOICES = localized_zones()


def zone_name(zone):
    return ZONE_NAMES.get(str(zone), str(zone))


class ZoneSelect(forms.Select):
    """Show aliases only once, retaining the exact value of a saved selection."""

    def optgroups(self, name, value, attrs=None):
        unique = {}
        for group in super().optgroups(name, value, attrs):
            option = group[1][0]
            if option["selected"] or option["label"] not in unique:
                unique[option["label"]] = group
        return list(unique.values())


class ZoneField(forms.ChoiceField):
    def __init__(self, **kwargs):
        super().__init__(
            choices=ZONE_CHOICES,
            widget=ZoneSelect(attrs={"data-zone-select": ""}),
            error_messages={"invalid_choice": "Выберите часовой пояс из списка."},
            **kwargs,
        )


def validate_zone(name):
    if name not in ZONES:
        raise ValidationError("Выберите часовой пояс из списка IANA.")


def user_zone(user):
    preference = getattr(user, "time_preference", None)
    return preference.zone if preference else LEGACY_ZONE


def personal_time(get_response):
    def middleware(request):
        request.view_zone = (
            user_zone(request.user) if request.user.is_authenticated else LEGACY_ZONE
        )
        if (
            request.method == "POST"
            and request.content_type in ("application/x-www-form-urlencoded", "multipart/form-data")
            and request.POST.get("view_zone", request.view_zone) != request.view_zone
        ):
            return HttpResponse(
                "Часовой пояс изменился. Откройте форму заново и проверьте время.", status=409
            )
        private = request.user.is_authenticated
        with timezone.override(request.view_zone):
            response = get_response(request)
        if private and response.get("Content-Type", "").startswith("text/html"):
            add_never_cache_headers(response)
        return response

    return middleware


def birthday_today():
    return timezone.localdate(timezone=BIRTH_ZONE)


def midnight(day, zone=None):
    """First instant of a civil day. A skipped day has an empty interval."""
    zone = zone or timezone.get_current_timezone()
    first = datetime.combine(day, time.min, zone)
    other = first.replace(fold=1)
    if first.utcoffset() >= other.utcoffset():
        return first  # Regular or repeated midnight, earliest occurrence.
    # A gap can start before midnight. Locate the transition itself in UTC.
    low, high = other.astimezone(UTC), first.astimezone(UTC)
    while high - low > timedelta(seconds=1):
        middle = low + timedelta(seconds=int((high - low).total_seconds()) // 2)
        if middle.astimezone(zone).date() < day:
            low = middle
        else:
            high = middle
    return high.astimezone(zone)


def wall_time(day, hour, zone=None):
    at = datetime.combine(day, hour, zone or timezone.get_default_timezone())
    if repeated(at):
        problem = "пропущено" if at.utcoffset() < at.replace(fold=1).utcoffset() else "повторяется"
        raise ValidationError(
            f"Из-за перевода часов время {at:%d.%m.%Y %H:%M} ({zone_name(at.tzinfo)}) {problem}. "
            "Выберите другое время."
        )
    return at


def repeated(at):
    return at.replace(fold=0).utcoffset() != at.replace(fold=1).utcoffset()


def offset_hint(value):
    if not value:
        return ""
    local = timezone.localtime(value)
    return f" UTC{local:%z}" if repeated(local) else ""


class ZoneForm(forms.Form):
    zone = ZoneField(label="Часовой пояс просмотра")
