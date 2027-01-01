import logging
import sqlite3
from contextlib import contextmanager
from time import sleep

from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction
from django.db.models import Count, F, Prefetch, Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from treatment.models import Intake
from treatment.services.schedule import deletion_prescriptions, deletion_version

from .charts import weight_chart
from .forms import ObservationForm, PetForm, ShareForm
from .identity import accounts
from .models import Observation, Pet, TimePreference
from .queries import visible_pets
from .zones import BIRTH_ZONE, ZoneForm, midnight, zone_name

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
            if accounts(user.username).exists():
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
                for key in ("start_date", "end_date", "course", "report_zone"):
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
    if request.method == "POST":
        with transaction.atomic():
            return pet_detail(request, pk)
    return pet_detail(request, pk)


def pet_detail(request, pk):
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
    taken = Q(intakes__status=Intake.Status.TAKEN, intakes__actual_at__lte=timezone.now())
    taken &= Q(intakes__marked_at=None) | Q(intakes__actual_at__lte=F("intakes__marked_at"))
    scheduled = ~Q(intakes__status=Intake.Status.CANCELLED)
    if animal.birth_date and animal.birth_date.year >= 2:
        birth = midnight(animal.birth_date, BIRTH_ZONE)
        scheduled &= Q(intakes__planned_at__gte=birth)
        taken &= scheduled & Q(intakes__actual_at__gte=birth)
    prescriptions = (
        deletion_prescriptions()
        .annotate(
            taken=Count("intakes", filter=taken),
            scheduled=Count("intakes", filter=scheduled),
        )
        .order_by("start_date", "pk")
    )
    if not owner:
        prescriptions = prescriptions.filter(published_at__isnull=False)
    courses = animal.courses.filter(deleted_at=None).prefetch_related(
        Prefetch("prescriptions", queryset=prescriptions)
    )
    groups = {"Действующие": [], "Предстоящие": [], "Завершённые": []}
    for course in courses:
        today = timezone.localdate(timezone=course.zone)
        if owner:
            course.deletion_version = deletion_version(course, course.prescriptions.all())
        course.has_history = any(rx.history_count for rx in course.prescriptions.all())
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


class PhotoSaveError(Exception):
    pass


@never_cache
def edit_pet(request, pk=None):
    editing = pk is not None
    animal = get_object_or_404(request.user.pets, pk=pk) if editing else Pet(owner=request.user)
    submitted = request.method == "POST"
    form = PetForm(
        request.POST if submitted else None,
        request.FILES if submitted else None,
        instance=animal,
    )
    context = {"form": form}
    if submitted and form.is_valid():
        try:
            if editing and "review" in request.POST:
                # This step only builds a draft. It cannot update the pet.
                current = get_object_or_404(request.user.pets, pk=pk)
                saved = False
            else:
                current, saved = save_pet(form, request.user)
        except PhotoSaveError:
            form.add_error("photo", "Не удалось сохранить фотографию. Изменения не сохранены.")
        except ValidationError as error:
            # A family member may have recorded an earlier intake after form validation.
            form.add_error("birth_date", error)
        except OperationalError as error:
            code = getattr(error.__cause__, "sqlite_errorcode", 0) & 0xFF
            if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            form.add_error(None, "Карточка обновляется. Проверьте правки и повторите сохранение.")
        else:
            if saved or not editing:
                if not saved:
                    messages.info(
                        request, "Карточка уже создана. Открыта первая сохранённая запись."
                    )
                return redirect("pet", current.pk)
            context = form.review_changes(current)
    return render(
        request,
        "form.html",
        {
            "section": "pets",
            "title": "Изменить карточку" if editing else "Добавить питомца",
            "back": reverse("pet", args=[pk]) if editing else reverse("pets"),
            "reselect_photo": "photo" in request.FILES,
            **context,
        },
    )


@contextmanager
def pet_transaction():
    # SQLite shared-cache returns LOCKED immediately even with a busy timeout.
    # Only retry BEGIN, never the body (which may already have written a file).
    started = False
    for attempt in range(6):
        try:
            with transaction.atomic(durable=True):
                started = True
                yield
            return
        except OperationalError as error:
            code = getattr(error.__cause__, "sqlite_errorcode", 0) & 0xFF
            if started or code != sqlite3.SQLITE_LOCKED or attempt == 5:
                raise
            sleep(0.01 * 2**attempt)


def save_pet(form, owner):
    animal = form.instance
    upload = form.cleaned_data["photo"]
    new_photo = None
    try:
        # Own the commit boundary so a failed commit also cleans up the upload.
        with pet_transaction():
            if animal.pk:
                previous = get_object_or_404(owner.pets.select_for_update(), pk=animal.pk)
                if previous.revision != form.cleaned_data["revision"]:
                    return previous, False
                if upload is None:
                    animal.photo = previous.photo.name
                else:
                    new_photo = store_pet_photo(animal, upload)
                    previous.delete_photo_after_commit()
                return form.save_once(owner=owner)

            # Claim the idempotent submission before writing a file to storage.
            saved_animal, saved = form.save_once(
                owner=owner, defaults={**form.cleaned_data, "photo": ""}
            )
            if saved and upload is not None:
                new_photo = store_pet_photo(saved_animal, upload)
                saved_animal.save(update_fields=["photo"])
            return saved_animal, saved
    except Exception:
        discard_pet_photo(new_photo)
        raise


def store_pet_photo(animal, upload):
    field = animal.photo
    storage = field.storage
    candidate = None
    try:
        # The filesystem may fail after creating a partial file but before
        # returning its name. Remember the unused UUID path for cleanup.
        name = field.field.generate_filename(animal, upload.name)
        candidate = storage.get_available_name(name, max_length=field.field.max_length)
        animal.photo = storage.save(candidate, upload, max_length=field.field.max_length)
        return storage, animal.photo.name
    except Exception as error:
        if candidate:
            discard_pet_photo((storage, candidate))
        logger.exception("Could not save pet photo")
        raise PhotoSaveError from error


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
    for note in notes:
        note.before_birth = animal.before_birth(note.observed_at)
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


def save_observation(form, user):
    # ModelForm validation has already copied the submitted fields onto instance.
    # Reload permissions and the saved values together under the write lock.
    note = form.instance
    with pet_transaction():
        animal = get_object_or_404(Pet.objects.select_for_update(), pk=note.pet_id)
        if animal.owner_id != user.pk:
            get_object_or_404(animal.access.select_for_update(), user=user)
        if note.pk:
            current = get_object_or_404(
                animal.observations.select_for_update(), pk=note.pk, author=user
            )
            if "review" in form.data or current.revision != form.cleaned_data["revision"]:
                return current, False
        animal.validate_observation_time(note.observed_at)
        return form.save_once(pet=animal, author=user)


@never_cache
def observation(request, pk, entry=None):
    animal = get_object_or_404(Pet.objects.visible(request.user), pk=pk)
    editing = entry is not None
    submitted = request.method == "POST"
    note = (
        get_object_or_404(animal.observations, pk=entry, author=request.user)
        if editing
        else Observation(pet=animal, author=request.user)
    )
    form = ObservationForm(request.POST if submitted else None, instance=note)
    context = {"form": form}
    if submitted and form.is_valid():
        try:
            current, saved = save_observation(form, request.user)
        except ValidationError as error:
            form.add_error("observed_at", error)
        else:
            if saved or not editing:
                if saved:
                    messages.success(request, "Наблюдение сохранено.")
                else:
                    messages.info(request, "Это наблюдение уже сохранено в дневнике.")
                return redirect("diary", pk)
            context = form.review_changes(current)
    return render(
        request,
        "form.html",
        {
            "section": "diary",
            "title": "Изменить наблюдение" if editing else "Новое наблюдение",
            "subtitle": f"{animal.name} · Время · {zone_name(request.view_zone)}",
            "back": reverse("diary", args=[pk]),
            **context,
        },
    )


@never_cache
@require_http_methods(["GET", "POST"])
def time_settings(request):
    form = ZoneForm(
        request.POST if request.method == "POST" else None, initial={"zone": request.view_zone}
    )
    if form.is_valid():
        zone = form.cleaned_data["zone"]
        TimePreference.objects.update_or_create(user=request.user, defaults={"zone": zone})
        messages.success(request, f"Часовой пояс просмотра сохранён · {zone_name(zone)}")
        return redirect("today")
    return render(
        request,
        "form.html",
        {
            "form": form,
            "title": "Часовой пояс",
            "back": reverse("today"),
            "subtitle": "Календарь, дневник и Telegram покажут ваше время. Сводки придут в выбранный местный час. Графики курсов и история сохранятся.",
        },
    )
