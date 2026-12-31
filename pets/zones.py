"""Civil time rules shared by HTTP views, schedules and Telegram workers."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, available_timezones

from django import forms
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.utils import timezone

LEGACY_ZONE = "Asia/Yekaterinburg"
BIRTH_ZONE = ZoneInfo(LEGACY_ZONE)
ZONES = available_timezones() - {"localtime", "Factory"}
ZONE_CHOICES = [(name, name) for name in sorted(ZONES)]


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
        with timezone.override(request.view_zone):
            return get_response(request)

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
            f"Из-за перевода часов время {at:%d.%m.%Y %H:%M} ({at.tzinfo}) {problem}. "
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
    zone = forms.ChoiceField(label="Часовой пояс просмотра", choices=ZONE_CHOICES)
