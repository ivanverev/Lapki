from django.contrib import admin
from django.utils.html import format_html

from treatment.admin import HistoryAdmin

from .models import Medication, SyncRun, species_choices


class SpeciesFilter(admin.SimpleListFilter):
    title = "Вид животного"
    parameter_name = "animal"

    def lookups(self, request, model_admin):
        return [(name, name) for name in species_choices()]

    def queryset(self, request, queryset):
        return queryset.for_species(self.value())


@admin.register(Medication)
class MedicationAdmin(HistoryAdmin):
    list_display = ("name", "number", "status", "external_uuid", "synced_at", "source")
    list_filter = (SpeciesFilter, "status", "producer", "prescription")
    search_fields = ("name", "number", "substances", "external_uuid")
    readonly_fields = ("source",)

    @admin.display(description="Источник")
    def source(self, item):
        if not item.from_registry:
            return "Вне реестра"
        return format_html('<a href="{}">Гален</a>', item.source_url)

    def get_search_results(self, request, queryset, search_term):
        matches, duplicates = super().get_search_results(request, queryset, search_term)
        return matches | queryset.search(search_term), duplicates


@admin.register(SyncRun)
class SyncRunAdmin(HistoryAdmin):
    list_display = (
        "started",
        "finished",
        "dry_run",
        "registry_page",
        "pages",
        "total",
        "created",
        "updated",
        "unchanged",
        "error",
    )
    search_fields = ("error",)
    list_filter = ("dry_run",)
