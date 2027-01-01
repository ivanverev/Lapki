import hashlib

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import DatabaseError
from django.db.models import Exists, OuterRef
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import cache_control, never_cache
from django.views.decorators.http import (
    require_GET,
    require_http_methods,
    require_POST,
    require_safe,
)
from django.views.decorators.vary import vary_on_headers

from .client import PAGE_SIZE
from .downloads import has_photo_source
from .forms import Filters, ProposalForm
from .models import SPECIES, CatalogProposal, Medication, SyncRun
from .normalize import RegistryError
from .on_demand import can_lookup
from .photos import IDENTITY, directory, leaflet_for, photo_for, photo_index
from .presentation import card_details, summary
from .proposals import submit
from .sync import extend_catalog, registry_progress
from .variants import other_releases, strength_options

PREVIEW_FIELDS = (
    "external_uuid",
    *IDENTITY,
    "illustration",
    "layouts",
    "from_registry",
    "source_id",
    "instructions",
    "updated_at",
)

SUMMARY = (
    "external_uuid",
    "status",
    "from_registry",
    "name",
    "form",
    "strength",
    "package",
    "producer",
    "number",
    "missing",
    "is_current",
    "expires",
    "prescription",
    "species",
    "for_cat",
    "for_dog",
    "substances",
)


@require_GET
@vary_on_headers("X-Requested-With", "X-Catalog-Stream")
def catalog(request):
    return catalog_results(
        request, partial=request.headers.get("X-Requested-With") == "XMLHttpRequest"
    )


@require_POST
@never_cache
def load_registry_page(request, number):
    if not settings.MEDICATION_AUTO_CATALOG:
        raise Http404
    try:
        extend_catalog(number)
    except (RegistryError, DatabaseError):
        return JsonResponse({"error": "Каталог неполный. Повторите загрузку и сверку."}, status=503)
    return catalog_results(request, partial=True, extending=True)


def with_release_matches(items):
    # Look across the entire catalog, even when a filter or page hides the other release.
    others = Medication.objects.filter(name=OuterRef("name")).exclude(pk=OuterRef("pk"))
    return items.annotate(
        has_namesake=Exists(others),
        shared_number=Exists(others.filter(number=OuterRef("number"))),
    )


def catalog_results(request, *, partial, extending=False):
    registry = registry_progress() if settings.MEDICATION_AUTO_CATALOG else {}
    streaming = (
        extending or bool(registry.get("next")) or request.headers.get("X-Catalog-Stream") == "1"
    )
    filters = Filters(request.GET)
    items = with_release_matches(filters.results()).only(
        *PREVIEW_FIELDS, "missing", "is_current", "expires"
    )
    # Imported names can sort before cards already rendered. Keep the current
    # stream in insertion order, including the final batch and any local pages.
    if streaming:
        items = items.order_by("pk")
    page = Paginator(items, PAGE_SIZE if streaming else 16).get_page(request.GET.get("page"))
    index = photo_index()
    for item in page:
        # A later registry batch can introduce a namesake of a card already on screen.
        item.details = card_details(item) if item.has_namesake or streaming else []
        photo = photo_for(item, index)
        item.lookup = not photo and can_lookup(item)
        item.photo_priority = item.lookup and has_photo_source(item)
        item.photo = photo or leaflet_for(item)
        item.is_leaflet = not photo and bool(item.photo)
    context = {
        "page": page,
        "partial": partial,
        "filters": filters,
        "registry": registry,
        "streaming": streaming,
    }
    if partial:
        return render(request, "medications/results.html", context)
    context.update(
        section="medications",
        title="Медикаменты",
        last_sync=SyncRun.objects.filter(dry_run=False, error="", finished__isnull=False).first(),
        empty=not page.paginator.count and not Medication.objects.exists(),
    )
    return render(request, "medications/list.html", context)


@require_http_methods(["GET", "POST"])
def propose(request):
    history = CatalogProposal.objects.filter(author=request.user).select_related("medication")
    form = ProposalForm(
        request.POST if request.method == "POST" else None,
        request.FILES or None,
        initial={"name": request.GET.get("name", "")[:300]},
    )
    if form.is_valid():
        if history.filter(state=CatalogProposal.State.PENDING).count() >= 10:
            form.add_error(None, "У вас уже 10 предложений на проверке.")
        else:
            _, created = submit(form, request.user)
            if created:
                messages.success(
                    request,
                    "Предложение отправлено. В назначении уже можно ввести название вручную.",
                )
            else:
                messages.info(request, "Вы уже отправляли это предложение.")
            return redirect("medication_propose")
    return render(
        request,
        "medications/propose.html",
        {
            "section": "medications",
            "title": "Предложить препарат",
            "form": form,
            "back": reverse("medications"),
            "history": history.order_by("-pk")[:10],
        },
    )


@require_GET
def detail(request, pk):
    item = get_object_or_404(Medication, pk=pk)
    photo = photo_for(item, photo_index())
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
    # Keep every row a (label, value) pair, including the strength field.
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
            "sync_error": item.from_registry
            and SyncRun.objects.filter(dry_run=False, finished__isnull=False)
            .order_by("-pk")
            .values_list("error", flat=True)
            .first(),
            "photo": photo or leaflet_for(item),
            "is_leaflet": not photo,
            "lookup": not photo and can_lookup(item),
            "blocks": blocks,
            "variants": other_releases(item),
            "strength_label": item._meta.get_field("strength").verbose_name,
            "strengths": strength_options(item),
        },
    )


@require_safe
@cache_control(private=True, max_age=86400)
def medication_photo(request, pk, digest):
    item = get_object_or_404(Medication.objects.only(*PREVIEW_FIELDS), pk=pk)
    photo = photo_for(item, photo_index()) or leaflet_for(item)
    if not photo or digest != photo["digest"]:
        raise Http404
    try:
        data = (directory() / f"{digest}.webp").read_bytes()
    except OSError as exc:
        raise Http404 from exc
    if hashlib.sha256(data).hexdigest() != digest:
        raise Http404
    return HttpResponse(data, content_type="image/webp")


@require_GET
def suggest(request):
    query = request.GET.get("q", "").strip()
    if not 2 <= len(query) <= 160:
        return JsonResponse({"results": [], "count": 0, "next": None})
    species = request.GET.get("species")
    items = Medication.objects.suggestions(query)
    if species in SPECIES and request.GET.get("all") != "1":
        items = items.for_species(species)
    pages = Paginator(items.only(*SUMMARY), 8)
    page = pages.get_page(request.GET.get("page", 1))
    return JsonResponse(
        {
            "results": [summary(item, species) for item in page],
            "count": pages.count,
            "next": page.next_page_number() if page.has_next() else None,
        }
    )
