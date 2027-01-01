from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.utils.html import format_html

from treatment.admin import HistoryAdmin

from .models import CatalogProposal, Medication, RegistryCheckpoint, SyncRun, species_choices
from .proposals import decide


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


@admin.register(RegistryCheckpoint)
class CheckpointAdmin(HistoryAdmin):
    list_display = ("id", "verified", "checked", "total")
    search_fields = ("=total", "ids")
    fields = ("verified", "checked", "total")
    readonly_fields = ("verified",)

    @admin.display(description="Загружено записей")
    def verified(self, obj):
        return len(obj.ids)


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


class ProposalDecision(forms.Form):
    decision = forms.ChoiceField(
        label="Решение",
        choices=(
            ("", "Выберите решение"),
            ("link", "Связать с карточкой"),
            ("publish", "Добавить новую карточку"),
            ("reject", "Отклонить"),
        ),
    )
    target = forms.IntegerField(label="ID существующего препарата", min_value=1, required=False)

    verified = forms.BooleanField(
        label="Я сверил фото, дозировку и фасовку. При создании подтверждаю, что это отдельный вариант",
        required=False,
    )
    replace = forms.BooleanField(label="Заменить существующее изображение", required=False)

    def clean(self):
        data = super().clean()
        if (data.get("decision") == "link") != bool(data.get("target")):
            raise forms.ValidationError("Укажите ID только для связи с существующим препаратом.")
        return data


@admin.register(CatalogProposal)
class ProposalAdmin(HistoryAdmin):
    list_display = ("name", "producer", "form", "strength", "package", "state", "author", "created")
    list_filter = ("state", "source", "created")
    search_fields = ("name", "producer", "form", "strength", "package", "author__username")
    actions = None
    change_form_template = "admin/medications/proposal.html"

    def change_view(self, request, object_id, form_url="", extra_context=None):
        entry = self.get_object(request, object_id)
        can_decide = (
            entry
            and self.has_view_permission(request, entry)
            and request.user.has_perm("medications.change_catalogproposal")
        )
        form = ProposalDecision(request.POST if request.method == "POST" else None)
        if request.method == "POST":
            if not can_decide:
                raise PermissionDenied
            if form.is_valid():
                action = form.cleaned_data["decision"]
                if action == "publish" and not request.user.has_perm("medications.add_medication"):
                    raise PermissionDenied
                if action == "link" and not request.user.has_perm("medications.change_medication"):
                    raise PermissionDenied
                try:
                    decide(
                        entry.pk,
                        action,
                        form.cleaned_data["target"],
                        verified=form.cleaned_data["verified"],
                        replace=form.cleaned_data["replace"],
                    )
                except Medication.DoesNotExist:
                    form.add_error("target", "Препарат не найден.")
                except ValueError as exc:
                    form.add_error(None, str(exc))
                else:
                    self.log_change(request, entry, action)
                    self.message_user(request, "Решение сохранено.", messages.SUCCESS)
                    return redirect(request.path)
            # Render validation errors via the read-only detail view.
            from copy import copy

            request = copy(request)
            request.method = "GET"
        extra_context = dict(extra_context or {})
        if can_decide and (entry.state == CatalogProposal.State.PENDING or form.errors):
            extra_context["decision_form"] = form
        return super().change_view(request, object_id, form_url, extra_context)
