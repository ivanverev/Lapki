from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Max, Min
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from medications.presentation import release_change, snapshot
from medications.presentation import summary as medication_summary
from pets.models import Pet
from reminders.context import reminder_badge
from reminders.models import Reminder

from .forms import CourseForm, PrescriptionForm, Slots, initial_slots, valid_draft
from .models import Course, Intake, Prescription, PrescriptionSlot
from .services import schedule


def owned_courses(user):
    return Course.objects.select_related("pet").filter(pet__owner=user, deleted_at=None)


def save_course(form, user):
    valid = form.is_valid()
    item = form.instance
    with schedule.schedule_write():
        if item.pk:
            current = get_object_or_404(owned_courses(user).select_for_update(), pk=item.pk)
            if not form.matches(current):
                return current, False
            if valid:
                return form.save_edit(), True
        elif valid:
            pet = get_object_or_404(user.pets.select_for_update(), pk=item.pet_id)
            return form.save_once(pet=pet)
    return None, False


def course(request, pet_id=None, pk=None):
    if pk:
        item = get_object_or_404(owned_courses(request.user), pk=pk)
    else:
        item = Course(
            pet=get_object_or_404(request.user.pets, pk=pet_id),
            start_date=timezone.localdate(),
            schedule_zone=request.view_zone,
        )
    form = CourseForm(request.POST if request.method == "POST" else None, instance=item)
    conflict = None
    if form.is_bound:
        try:
            current, saved = save_course(form, request.user)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            if current and pk and not saved:
                conflict = current
            elif current:
                if saved:
                    messages.success(request, "Курс сохранён.")
                else:
                    messages.info(request, "Этот курс уже сохранён.")
                return redirect("pet", current.pet_id)
    return render(
        request,
        "form.html",
        {
            "section": "pets",
            "title": "Изменить курс" if pk else "Новый курс",
            "subtitle": item.pet,
            "form": form,
            "schedule_conflict": conflict,
            "back": reverse("pet", args=[item.pet_id]),
        },
    )


def save_draft(form, slots, user):
    valid = valid_draft(form, slots)
    item = form.instance
    with schedule.schedule_write():
        if item.pk:
            current = get_object_or_404(
                schedule.owned_prescriptions(user).select_for_update(), pk=item.pk
            )
            if current.published_at or not form.matches(current):
                return current, False
        if not valid or not form.lock_release():
            return None, False
        if item.pk:
            form.save_edit()
            current.slots.all().delete()
        else:
            course = get_object_or_404(owned_courses(user).select_for_update(), pk=item.course_id)
            if not course.start_date <= item.start_date <= item.end_date <= course.end_date:
                form.add_error(None, "Даты курса изменились. Проверьте период назначения.")
                return None, False
            item, saved = form.save_once(
                course=course,
                defaults={
                    **{key: getattr(item, key) for key in form._meta.fields},
                    "release_snapshot": item.release_snapshot,
                },
            )
            if not saved:
                return item, False
        PrescriptionSlot.objects.bulk_create(
            [PrescriptionSlot(prescription=item, weekday=d, local_time=t) for d, t in slots.pairs]
        )
        return item, True


def draft(request, course_id=None, pk=None):
    data = request.POST if request.method == "POST" else None
    if pk:
        item = get_object_or_404(schedule.owned_prescriptions(request.user), pk=pk)
        if item.published_at and data is None:
            raise Http404
    else:
        c = get_object_or_404(owned_courses(request.user), pk=course_id)
        item = Prescription(course=c, start_date=c.start_date, end_date=c.end_date)
    c = item.course
    form = PrescriptionForm(data, instance=item)
    slots = Slots(data, initial=initial_slots(item), prefix="slots")
    conflict = None
    if form.is_bound:
        try:
            current, saved = save_draft(form, slots, request.user)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            if current and pk and not saved:
                conflict = current
                c = current.course
            elif current:
                if not saved:
                    messages.info(
                        request, "Назначение уже сохранено. График остался без изменений."
                    )
                return redirect("rx", current.pk)
    selected = form.cleaned_data.get("medication") if form.is_bound else item.medication
    release_notice = ""
    if not form.is_bound and selected and snapshot(selected) != item.release_snapshot:
        release_notice = release_change(item.release_snapshot, snapshot(selected))
    back = reverse("rx", args=[pk]) if pk else reverse("pet", args=[c.pet_id])
    return render(
        request,
        "form.html",
        {
            "section": "pets",
            "title": "Черновик назначения",
            "form": form,
            "slots": slots,
            "input_zone": c.schedule_zone,
            "schedule_conflict": conflict,
            "animal_species": c.pet.species,
            "release_notice": release_notice,
            "selected": medication_summary(selected, c.pet.species) if selected else None,
            "back": back,
            "subtitle": f"{c} · {c.start_date:%d.%m.%Y} – {c.end_date:%d.%m.%Y}",
            "submit": "Сохранить и проверить график",
        },
    )


def rx(request, pk):
    item = get_object_or_404(
        Prescription.objects.select_related("course__pet", "medication").prefetch_related("slots"),
        pk=pk,
        course__pet__in=Pet.objects.visible(request.user),
        course__deleted_at=None,
    )
    owner = item.course.pet.owner_id == request.user.pk
    if not owner and not item.published_at:
        raise Http404
    preview = plan = error = None
    if item.published_at:
        # Keep published history independent of subsequent changes to IANA rules.
        preview = item.intakes.aggregate(
            count=Count("pk"), first=Min("planned_at"), last=Max("planned_at")
        )
    else:
        try:
            preview = schedule.summary(item)
            plan = schedule.publication_plan(item, preview["count"])
        except ValidationError as exc:
            error = " ".join(exc.messages)
    return render(
        request,
        "rx.html",
        {
            "section": "pets",
            "title": item.medicine_name,
            "rx": item,
            "med_note": item.medication.species_note(item.course.pet.species)
            if item.medication_id
            else "",
            "owner": owner,
            "preview": preview,
            "publication_error": error,
            "preview_version": plan.version if plan else None,
            "overlaps": plan.overlaps if plan else [],
            "overlap_count": sum(match.count for match in plan.overlaps) if plan else 0,
        },
    )


@require_POST
def change(request, pk, action):
    try:
        if action == "publish":
            versions = request.POST.getlist("preview_version")
            created = schedule.publish(
                pk,
                user=request.user,
                expected_version=versions[0] if len(versions) == 1 else None,
                confirmations=request.POST.getlist("confirm_overlap"),
            )
            if created:
                messages.success(request, "График опубликован в календаре.")
            else:
                messages.info(request, "График уже опубликован.")
        else:
            with transaction.atomic():
                get_object_or_404(
                    Prescription, pk=pk, course__pet__owner=request.user, course__deleted_at=None
                )
                schedule.close(pk)
            messages.success(request, "Будущие приёмы закрытого назначения отменены.")
    except Prescription.DoesNotExist as exc:
        raise Http404 from exc
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    return redirect("rx", pk)


@require_POST
@transaction.atomic
def delete_course(request, pk):
    item = get_object_or_404(
        Course.objects.select_for_update(), pk=pk, pet__owner=request.user, deleted_at=None
    )
    if request.POST.get("confirm") != "delete":
        return JsonResponse({"error": "Подтвердите удаление курса."}, status=400)

    rows = Intake.objects.filter(prescription__course=item)
    has_history = rows.with_history().exists()
    prescriptions = list(schedule.deletion_prescriptions().filter(course=item))
    version = schedule.deletion_version(item, prescriptions)
    if request.POST.getlist("version") != [version] or (
        has_history and request.POST.get("history") != "yes"
    ):
        return JsonResponse(
            {
                "version": version,
                "title": item.title,
                "history": has_history,
                "prescriptions": [
                    f"№{rx.pk} {rx.medicine_name} · {rx.dose_text} · {rx.state} · отметок с историей {rx.history_count}"
                    for rx in prescriptions
                ],
            },
            status=409,
        )

    item.deleted_at = timezone.now()
    item.save(update_fields=["deleted_at"])
    rows.filter(status="planned").update(status="cancelled")
    Reminder.objects.filter(intake__in=rows, state=Reminder.State.PENDING).update(
        state=Reminder.State.FINISHED
    )
    return JsonResponse({"due": reminder_badge(request)["due_today"].count()})
