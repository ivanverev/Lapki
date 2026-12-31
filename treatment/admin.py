from django.contrib import admin

from pets.zones import zone_name

from .models import Course, Intake, IntakeCorrection, Prescription, PrescriptionSlot


class HistoryAdmin(admin.ModelAdmin):
    """Use the application workflows for changes to the schedule."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Course)
class CourseAdmin(HistoryAdmin):
    list_display = ("title", "pet", "start_date", "end_date", "display_zone", "deleted_at")
    exclude = ("schedule_zone",)
    readonly_fields = ("display_zone",)

    @admin.display(description="Часовой пояс графика")
    def display_zone(self, obj):
        return zone_name(obj.schedule_zone)

    search_fields = ("title", "pet__name")


@admin.register(Prescription)
class PrescriptionAdmin(HistoryAdmin):
    list_display = ("medicine_name", "course", "published_at", "closed_at")
    search_fields = ("medicine_name", "course__title", "course__pet__name")


@admin.register(PrescriptionSlot)
class SlotAdmin(HistoryAdmin):
    list_display = ("prescription", "weekday", "local_time")
    search_fields = ("prescription__medicine_name", "prescription__course__pet__name")


@admin.register(Intake)
class IntakeAdmin(HistoryAdmin):
    list_display = ("prescription", "planned_at", "status", "actual_at", "marked_by")
    search_fields = (
        "prescription__medicine_name",
        "prescription__course__pet__name",
        "marked_by__username",
    )
    list_filter = ("status",)


@admin.register(IntakeCorrection)
class IntakeCorrectionAdmin(HistoryAdmin):
    list_display = ("intake", "previous_status", "status", "changed_by", "changed_at")
    list_select_related = ("intake__prescription", "changed_by")
    search_fields = (
        "intake__prescription__medicine_name",
        "intake__prescription__course__pet__name",
        "previous_marked_by__username",
        "changed_by__username",
        "reason",
    )
