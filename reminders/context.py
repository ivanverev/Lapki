from django.utils import timezone
from django.utils.functional import SimpleLazyObject

from treatment.services.calendar import accessible, request_time
from treatment.services.schedule import midnight


def reminder_badge(request):
    """The site shows all accessible pets, including those not subscribed in Telegram."""
    if not request.user.is_authenticated:
        return {}
    now = request_time(request)
    rows = (
        accessible(request.user)
        .open_due(now)
        .filter(planned_at__gte=midnight(timezone.localdate(now)))
    )
    return {"due_today": rows, "due_count": SimpleLazyObject(rows.count)}
