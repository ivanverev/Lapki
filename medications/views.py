from django.core.paginator import Paginator
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET
from django.views.decorators.vary import vary_on_headers

from .forms import Filters
from .models import SPECIES, Medication, SyncRun
from .presentation import summary

SUMMARY = (
    "name",
    "form",
    "strength",
    "producer",
    "number",
    "is_current",
    "expires",
    "prescription",
    "species",
    "for_cat",
    "for_dog",
    "substances",
)


@require_GET
@vary_on_headers("X-Requested-With")
def catalog(request):
    filters = Filters(request.GET)
    items = filters.results().only("name", "is_current", "expires")
    page = Paginator(items, 16).get_page(request.GET.get("page"))
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return render(request, "medications/results.html", {"page": page})
    return render(
        request,
        "medications/list.html",
        {
            "section": "medications",
            "title": "Медикаменты",
            "filters": filters,
            "last_sync": SyncRun.objects.filter(
                dry_run=False, error="", finished__isnull=False
            ).first(),
            "page": page,
            "empty": not page.paginator.count and not Medication.objects.exists(),
        },
    )


@require_GET
def detail(request, pk):
    item = get_object_or_404(Medication, pk=pk)
    sections = [
        (
            "Общая информация",
            (
                "chemical_name",
                "form",
                "strength",
                "package",
                "group",
                "producer",
                "country",
                "sales",
            ),
        ),
        ("Состав и действующие вещества", ("substances", "composition")),
        ("Применение", ("indications", "contraindications", "side_effects")),
        ("Хранение", ("storage", "shelf_life")),
        ("Регистрация", ("number", "status", "registered", "expires")),
    ]
    blocks = [
        (title, [(item._meta.get_field(k).verbose_name, getattr(item, k)) for k in keys])
        for title, keys in sections
    ]
    return render(
        request,
        "medications/detail.html",
        {
            "section": "medications",
            "title": item.name,
            "item": item,
            "blocks": blocks,
        },
    )


@require_GET
def suggest(request):
    query = request.GET.get("q", "").strip()
    if not 2 <= len(query) <= 160:
        return JsonResponse({"results": []})
    species = request.GET.get("species")
    items = Medication.objects.search(query)
    if species in SPECIES and request.GET.get("all") != "1":
        items = items.for_species(species)
    return JsonResponse({"results": [summary(item, species) for item in items.only(*SUMMARY)[:8]]})
