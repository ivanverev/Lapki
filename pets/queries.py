from django.db.models import OuterRef, Subquery

from .models import Observation, Pet


def visible_pets(user):
    last = Observation.objects.filter(pet_id=OuterRef("pk"), weight_kg__isnull=False)
    return Pet.objects.visible(user).annotate(weight=Subquery(last.values("weight_kg")[:1]))
