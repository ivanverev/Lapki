from django.db.models import OuterRef, Subquery

from .models import Observation, Pet


def visible_pets(user):
    latest_weight = (
        Observation.objects.filter(pet_id=OuterRef("pk"), weight_kg__isnull=False)
        .order_by("-observed_at", "-pk")
        .values("weight_kg")[:1]
    )
    return Pet.objects.visible(user).annotate(weight=Subquery(latest_weight))
