from django.contrib import admin

from .models import Course, Intake, Prescription, PrescriptionSlot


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
    list_display = ("title", "pet", "start_date", "end_date")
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
