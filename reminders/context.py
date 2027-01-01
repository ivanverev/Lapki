from datetime import timedelta

from django.utils import timezone
from django.utils.functional import SimpleLazyObject

from pets.civil import civil_dates
from treatment.services.calendar import accessible, request_time


def reminder_badge(request):
    """The site shows all accessible pets, including those not subscribed in Telegram."""
    if not request.user.is_authenticated:
        return {}
    now = request_time(request)
    rows = (
        accessible(request.user)
        .open_due(now)
        .filter(civil_dates(timezone.localdate(now), timezone.localdate(now) + timedelta(days=1)))
    )
    return {"due_today": rows, "due_count": SimpleLazyObject(rows.count)}
