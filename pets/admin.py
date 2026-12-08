from django.contrib import admin

from .models import Observation, Pet, PetAccess


@admin.register(Pet)
class PetAdmin(admin.ModelAdmin):
    list_display = ("name", "species", "breed", "owner")
    search_fields = ("name", "breed", "owner__username")
    exclude = ("photo",)


@admin.register(PetAccess)
class AccessAdmin(admin.ModelAdmin):
    list_display = ("pet", "user", "created_at")
    search_fields = ("pet__name", "user__username")


@admin.register(Observation)
class ObservationAdmin(admin.ModelAdmin):
    list_display = ("pet", "author", "observed_at", "weight_kg", "appetite", "activity")
    search_fields = ("pet__name", "author__username", "note")
