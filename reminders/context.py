from django.utils import timezone
from django.utils.functional import SimpleLazyObject

from treatment.services.calendar import accessible
from treatment.services.schedule import midnight


def reminder_badge(request):
    """The site shows all accessible pets, including those not subscribed in Telegram."""
    if not request.user.is_authenticated:
        return {}
    now = timezone.now()
    rows = accessible(request.user).filter(
        status="planned",
        planned_at__range=(midnight(timezone.localdate(now)), now),
        prescription__published_at__isnull=False,
        prescription__closed_at=None,
    )
    return {"due_today": rows, "due_count": SimpleLazyObject(rows.count)}
