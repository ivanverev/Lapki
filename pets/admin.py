from django.contrib import admin

from .forms import ObservationAdminForm, PetAdminForm
from .identity import Fold, login_key
from .models import Observation, Pet, PetAccess, TimePreference
from .zones import zone_name


class UnicodeSearchAdmin(admin.ModelAdmin):
    def get_search_fields(self, request):
        return [f"folded{i}" for i in range(len(self.search_fields))]

    def get_search_results(self, request, queryset, search_term):
        if not search_term:
            return queryset, False
        fields = {f"folded{i}": Fold(name) for i, name in enumerate(self.search_fields)}
        return super().get_search_results(request, queryset.alias(**fields), login_key(search_term))


class RevisionAdmin(UnicodeSearchAdmin):
    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        # Django wraps the change form POST in a transaction.
        return queryset.select_for_update() if request.method == "POST" else queryset


@admin.register(Pet)
class PetAdmin(RevisionAdmin):
    form = PetAdminForm
    list_display = ("name", "species", "breed", "owner")
    search_fields = ("name", "custom_species", "breed", "owner__username")
    exclude = ("photo",)


@admin.register(PetAccess)
class AccessAdmin(UnicodeSearchAdmin):
    list_display = ("pet", "user", "created_at")
    search_fields = ("pet__name", "user__username")


@admin.register(Observation)
class ObservationAdmin(RevisionAdmin):
    form = ObservationAdminForm
    list_display = ("pet", "author", "observed_at", "weight_kg", "appetite", "activity")
    search_fields = ("pet__name", "author__username", "note")


@admin.register(TimePreference)
class TimePreferenceAdmin(admin.ModelAdmin):
    list_display = ("user", "display_zone")
    search_fields = ("user__username", "zone")
    readonly_fields = ("user", "display_zone")
    fields = readonly_fields

    @admin.display(description="Часовой пояс")
    def display_zone(self, obj):
        return zone_name(obj.zone)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
