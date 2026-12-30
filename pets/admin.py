from django.contrib import admin

from .forms import ObservationAdminForm, PetAdminForm
from .models import Observation, Pet, PetAccess


@admin.register(Pet)
class PetAdmin(admin.ModelAdmin):
    form = PetAdminForm
    list_display = ("name", "species", "breed", "owner")
    search_fields = ("name", "breed", "owner__username")
    exclude = ("photo",)

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        # Django wraps the change form POST in a transaction.
        return queryset.select_for_update() if request.method == "POST" else queryset


@admin.register(PetAccess)
class AccessAdmin(admin.ModelAdmin):
    list_display = ("pet", "user", "created_at")
    search_fields = ("pet__name", "user__username")


@admin.register(Observation)
class ObservationAdmin(admin.ModelAdmin):
    form = ObservationAdminForm
    list_display = ("pet", "author", "observed_at", "weight_kg", "appetite", "activity")
    search_fields = ("pet__name", "author__username", "note")
