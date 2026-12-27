import logging

from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.forms import UserCreationForm
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from treatment.models import Intake, Prescription

from .charts import weight_chart
from .forms import ObservationForm, PetForm, ShareForm
from .models import Observation, Pet
from .queries import visible_pets

logger = logging.getLogger(__name__)


@login_not_required
def register(request):
    if request.user.is_authenticated:
        return redirect("today")
    form = UserCreationForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        # Hash first, then recheck the username under SQLite's IMMEDIATE write lock.
        user = form.save(commit=False)
        with transaction.atomic():
            if get_user_model().objects.filter(username__iexact=user.username).exists():
                form.add_error("username", user.unique_error_message(type(user), ["username"]))
            else:
                user.save()
        if user.pk:
            login(request, user)
            return redirect("today")
    return render(request, "auth.html", {"form": form, "signup": True})


def pets(request, section="pets"):
    animals = list(visible_pets(request.user))
    title, target = {
        "pets": ("Питомцы", "pet"),
        "diary": ("Дневник", "diary"),
        "reports": ("Отчёты", "report"),
    }[section]
    # A pet saved in this tab can have been deleted or unshared since the last visit.
    resume = request.GET.get("resume")
    if resume:
        selected = next((pet for pet in animals if str(pet.pk) == resume), None)
        if selected:
            filters = {}
            if target == "report":
                for key in ("start_date", "end_date", "course"):
                    if key in request.GET:
                        filters[key] = request.GET[key]
            return redirect(reverse(target, args=[selected.pk], query=filters))
    if section != "pets" and len(animals) == 1:
        return redirect(target, animals[0].pk)
    return render(
        request,
        "pets/list.html",
        {"section": section, "title": title, "animals": animals, "target": target},
    )


def pet(request, pk):
    animal = get_object_or_404(visible_pets(request.user).select_related("owner"), pk=pk)
    owner = animal.owner == request.user
    form = None
    if owner:
        form = ShareForm(request.POST if request.method == "POST" else None, pet=animal)
        if request.method == "POST" and form.is_valid():
            animal.access.get_or_create(user=form.cleaned_data["username"])
            messages.success(request, "Семейный доступ открыт.")
            return redirect("pet", pk)
    elif request.method == "POST":
        raise Http404
    prescriptions = Prescription.objects.annotate(
        marked=Count("intakes", filter=Q(intakes__status__in=["taken", "skipped"])),
        taken=Count("intakes", filter=Q(intakes__status=Intake.Status.TAKEN)),
        scheduled=Count("intakes", filter=~Q(intakes__status=Intake.Status.CANCELLED)),
    ).order_by("start_date", "pk")
    if not owner:
        prescriptions = prescriptions.filter(published_at__isnull=False)
    courses = animal.courses.filter(deleted_at=None).prefetch_related(
        Prefetch("prescriptions", queryset=prescriptions)
    )
    groups = {"Действующие": [], "Предстоящие": [], "Завершённые": []}
    today = timezone.localdate()
    for course in courses:
        course.has_history = any(rx.marked for rx in course.prescriptions.all())
        for rx in course.prescriptions.all():
            if not rx.published_at:
                continue
            rx.percent = round(100 * rx.taken / rx.scheduled, 1) if rx.scheduled else None
            if rx.closed_at or rx.end_date < today:
                groups["Завершённые"].append(rx)
            elif rx.start_date > today:
                groups["Предстоящие"].append(rx)
            else:
                groups["Действующие"].append(rx)
    return render(
        request,
        "pets/detail.html",
        {
            "section": "pets",
            "title": animal.name,
            "pet": animal,
            "owner": owner,
            "form": form,
            "courses": courses,
            "medication_groups": groups,
            "members": animal.access.select_related("user") if owner else [],
        },
    )


@require_POST
@transaction.atomic
def revoke(request, pk, member):
    animal = get_object_or_404(request.user.pets.select_for_update(), pk=pk)
    get_object_or_404(animal.access, pk=member).delete()
    messages.success(request, "Доступ отозван. История записей сохранена.")
    return redirect("pet", pk)


@require_safe
@never_cache
def pet_photo(request, pk):
    animal = get_object_or_404(Pet.objects.visible(request.user).exclude(photo=""), pk=pk)
    try:
        return FileResponse(animal.photo.open("rb"), content_type="image/webp")
    except FileNotFoundError as error:
        raise Http404 from error


def edit_pet(request, pk=None):
    editing = pk is not None
    animal = get_object_or_404(request.user.pets, pk=pk) if editing else Pet(owner=request.user)
    submitted = request.method == "POST"
    form = PetForm(
        request.POST if submitted else None,
        request.FILES if submitted else None,
        instance=animal,
    )
    if submitted and form.is_valid():
        animal, saved = save_pet(form, request.user)
        if not saved:
            messages.info(request, "Карточка уже создана. Открыта первая сохранённая запись.")
        return redirect("pet", animal.pk)
    return render(
        request,
        "form.html",
        {
            "section": "pets",
            "form": form,
            "title": "Изменить карточку" if editing else "Добавить питомца",
            "back": reverse("pet", args=[pk]) if editing else reverse("pets"),
        },
    )


def save_pet(form, owner):
    animal = form.instance
    upload = form.cleaned_data["photo"]
    new_photo = None
    try:
        with transaction.atomic():
            if animal.pk:
                previous = get_object_or_404(owner.pets.select_for_update(), pk=animal.pk)
                if upload is None:
                    animal.photo = previous.photo.name
                else:
                    field = animal.photo
                    field.save(upload.name, upload, save=False)
                    new_photo = (field.storage, field.name)
                    previous.delete_photo_after_commit()
                return form.save_once(owner=owner)

            # Claim the idempotent submission before writing a file to storage.
            form.cleaned_data["photo"] = ""
            saved_animal, saved = form.save_once(owner=owner)
            if saved and upload is not None:
                field = saved_animal.photo
                field.save(upload.name, upload, save=False)
                new_photo = (field.storage, field.name)
                saved_animal.save(update_fields=["photo"])
            return saved_animal, saved
    except Exception:
        discard_pet_photo(new_photo)
        raise


def discard_pet_photo(photo):
    if photo is not None:
        storage, name = photo
        try:
            storage.delete(name)
        except Exception:
            logger.exception("Could not remove unreferenced pet photo %s", name)


@require_http_methods(["GET", "HEAD", "POST"])
def delete_pet(request, pk):
    if request.method == "POST":
        with transaction.atomic():
            animal = get_object_or_404(request.user.pets.select_for_update(), pk=pk)
            animal.delete()
        messages.success(request, f"Карточка «{animal.name}» удалена.")
        return redirect("pets")
    animal = get_object_or_404(request.user.pets, pk=pk)
    return render(
        request, "pets/delete.html", {"section": "pets", "title": "Удалить питомца", "pet": animal}
    )


def diary(request, pk):
    animal = get_object_or_404(visible_pets(request.user), pk=pk)
    notes = list(animal.observations.select_related("author"))
    return render(
        request,
        "pets/diary.html",
        {
            "section": "diary",
            "title": "Дневник",
            "pet": animal,
            "notes": notes,
            "animals": visible_pets(request.user),
            "charts": weight_chart(reversed(notes)),
        },
    )


def observation(request, pk, entry=None):
    if request.method == "POST":
        with transaction.atomic():
            get_object_or_404(Pet.objects.select_for_update().only("pk"), pk=pk)
            return _observation(request, pk, entry)
    return _observation(request, pk, entry)


def _observation(request, pk, entry):
    animal = get_object_or_404(Pet.objects.visible(request.user), pk=pk)
    editing = entry is not None
    submitted = request.method == "POST"
    note = (
        get_object_or_404(animal.observations, pk=entry, author=request.user)
        if editing
        else Observation(pet=animal, author=request.user)
    )
    form = ObservationForm(request.POST if submitted else None, instance=note)
    if submitted and form.is_valid():
        _, saved = form.save_once(pet=animal, author=request.user)
        if saved:
            messages.success(request, "Наблюдение сохранено.")
        else:
            messages.info(request, "Это наблюдение уже сохранено в дневнике.")
        return redirect("diary", pk)
    return render(
        request,
        "form.html",
        {
            "section": "diary",
            "title": "Изменить наблюдение" if editing else "Новое наблюдение",
            "subtitle": f"{animal.name} · Время Екатеринбурга",
            "form": form,
            "back": reverse("diary", args=[pk]),
        },
    )
