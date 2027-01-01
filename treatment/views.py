import json
from datetime import timedelta
from hashlib import sha256
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from pets.models import Pet
from pets.queries import visible_pets
from pets.zones import ZONES

from .forms import CalendarForm, CorrectionForm, MarkForm, ReportForm, UndoMarkForm
from .models import STATUS_LABELS, Course, Intake, IntakeCorrection
from .services.calendar import accessible, calendar_data, daily_summary, request_time
from .services.reporting import INVALID_LABEL, get_report_data, summarize
from .services.schedule import correct_mark, mark, recorded_time_error, undo_mark


def today(request):
    context = daily_summary(request.user, request_time(request))
    animals = context["animals"]
    if context["pet_count"] == 1:
        target = reverse("observe", args=[animals[0].pk])
    else:
        target = reverse("diaries" if animals else "new_pet")
    context.update(title="Сегодня", section="today", observation_url=target)
    return render(request, "today.html", context)


def calendar(request):
    params = request.GET.copy()
    as_of = request_time(request)
    params.setdefault("date", timezone.localdate(as_of).isoformat())
    params.setdefault("mode", "month")
    form = CalendarForm(params, user=request.user)
    context = {"title": "Календарь", "section": "calendar", "form": form}
    if form.is_valid():
        context.update(calendar_data(request.user, form.cleaned_data, params.dict(), as_of))
    return render(request, "calendar.html", context)


def intake_back(request):
    back = request.GET.get("back", "/")
    if not url_has_allowed_host_and_scheme(
        back, {request.get_host()}, require_https=request.is_secure()
    ):
        return "/"
    return back


def visible_intake(request, pk):
    row = get_object_or_404(
        Intake.objects.select_related("prescription__course__pet", "marked_by"),
        pk=pk,
        prescription__course__pet__in=Pet.objects.visible(request.user),
    )
    if not row.in_calendar and not (request.method in ("GET", "HEAD") and row.in_archive):
        raise Http404
    return row


def intake_snapshot(row, user, as_of):
    state = row.state_at(as_of)
    problem = recorded_time_error(row, as_of)
    snapshot = {
        "viewer": user.pk,
        "zone": timezone.get_current_timezone_name(),
        "status": row.status,
        "state": state,
        "label": INVALID_LABEL if problem else STATUS_LABELS[state],
        "time_problem": problem,
        "revision": row.revision,
        "marked_by": str(row.marked_by) if row.marked_by_id else None,
        "actual_at": timezone.localtime(row.actual_at).isoformat() if row.actual_at else None,
        "marked_at": timezone.localtime(row.marked_at).isoformat() if row.marked_at else None,
        "archived": row.in_archive,
        "closed": bool(row.prescription.closed_at),
        "can_mark": row.can_mark_at(as_of) and not problem,
        "can_correct": row.can_correct(user, as_of),
    }
    # The first mark leaves revision at zero. Time and access can change independently too.
    snapshot["version"] = sha256(json.dumps(snapshot).encode()).hexdigest()
    return snapshot


@never_cache
@require_GET
def intake_state(request, pk):
    try:
        row = visible_intake(request, pk)
    except Http404:
        return JsonResponse({}, status=404)
    snapshot = intake_snapshot(row, request.user, request_time(request))
    version = request.headers.get("X-Intake-Version")
    if version and version != snapshot["version"]:
        context = intake_context(row, snapshot, intake_back(request))
        context["refreshing"] = True
        snapshot["html"] = render_to_string("intake_card.html", context, request=request)
    return JsonResponse(snapshot)


@never_cache
def intake(request, pk):
    row = visible_intake(request, pk)
    back = intake_back(request)
    form = None
    if request.method == "POST" and row.can_mark_at(request_time(request)):
        form = MarkForm(request.POST)
        if form.is_valid():
            try:
                saved = mark(
                    row.pk,
                    request.user,
                    confirmation=request.POST.get("confirmation"),
                    **form.cleaned_data,
                )
            except ValidationError as error:
                form.add_mark_error(error)
            else:
                if saved:
                    messages.success(request, "Отметка сохранена.")
                    return redirect(back)
                row = get_object_or_404(accessible(request.user), pk=pk)
                form = None
                if row.can_mark_at(request_time(request)):
                    messages.error(request, "Приём уже изменился. Проверьте его перед отметкой.")
    if request.method == "POST" and row.marked_by_id:
        messages.info(request, "Этот приём уже отмечен. Повторная отправка ничего не изменила.")
    return intake_page(request, row, back, form=form)


def intake_context(row, snapshot, back, *, form=None, correction=None, undo=None):
    if form is None and snapshot["can_mark"]:
        form = MarkForm(
            initial={"revision": row.revision, "status": "taken", "actual_at": timezone.localtime()}
        )
    if undo is None and snapshot["can_correct"]:
        undo = UndoMarkForm(initial={"revision": row.revision})
    if correction is None and snapshot["can_correct"]:
        correction = CorrectionForm(
            initial={"revision": row.revision, "status": row.status, "actual_at": row.actual_at}
        )
    history = (
        row.corrections.select_related("previous_marked_by", "changed_by") if row.revision else []
    )
    return {
        "title": "Приём",
        "section": "calendar",
        "row": row,
        "snapshot": snapshot,
        "form": form,
        "back": back,
        "correction": correction,
        "undo": undo,
        "history": history,
    }


def intake_page(request, row, back, **forms):
    snapshot = intake_snapshot(row, request.user, request_time(request))
    context = intake_context(row, snapshot, back, **forms)
    return render(request, "intake.html", context)


@never_cache
@require_POST
def correct_intake(request, pk):
    row = get_object_or_404(
        accessible(request.user).correctable_by(request.user, request_time(request)), pk=pk
    )
    back = intake_back(request)
    form = CorrectionForm(request.POST)
    if form.is_valid():
        try:
            saved = correct_mark(
                pk,
                request.user,
                confirmation=request.POST.get("confirmation"),
                **form.cleaned_data,
            )
        except ValidationError as error:
            form.add_mark_error(error)
        else:
            if saved:
                messages.success(request, "Отметка исправлена. Изменение сохранено в журнале.")
            else:
                messages.error(request, "Отметка уже изменилась. Проверьте текущий результат.")
            return redirect(reverse("intake", args=[pk], query={"back": back}))
    return intake_page(request, row, back, correction=form)


@never_cache
@require_POST
def undo_intake(request, pk):
    row = get_object_or_404(accessible(request.user), pk=pk)
    back = intake_back(request)
    if (
        row.can_mark_at(request_time(request))
        and row.revision
        and row.prescription.course.pet.owner_id == request.user.pk
    ):
        messages.info(request, "Отметка уже отменена. Проверьте текущий результат.")
        return redirect(reverse("intake", args=[pk], query={"back": back}))
    if not row.can_correct(request.user, request_time(request)):
        raise Http404
    form = UndoMarkForm(request.POST)
    if form.is_valid():
        try:
            saved = undo_mark(
                pk,
                request.user,
                revision=form.cleaned_data["revision"],
                reason=form.cleaned_data["reason"],
            )
        except ValidationError as error:
            form.add_error(None, error)
        else:
            if saved:
                messages.success(request, "Отметка отменена. Прежний результат сохранён в журнале.")
            else:
                messages.error(request, "Отметка уже изменилась. Проверьте текущий результат.")
            return redirect(reverse("intake", args=[pk], query={"back": back}))
    return intake_page(request, row, back, undo=form)


def archived_history(request, pk):
    pet = get_object_or_404(Pet.objects.visible(request.user), pk=pk)
    rows = (
        Intake.objects.archived()
        .filter(prescription__course__pet=pet)
        .select_related("prescription__course")
        .order_by("-planned_at", "-pk")
    )
    return render(
        request,
        "archived_history.html",
        {
            "section": "pets",
            "title": "История удалённых курсов",
            "pet": pet,
            "page": Paginator(rows, 20).get_page(request.GET.get("page")),
        },
    )


def correction_log(request, pk):
    pet = get_object_or_404(Pet.objects.visible(request.user), pk=pk)
    changes = IntakeCorrection.objects.filter(intake__prescription__course__pet=pet).select_related(
        "intake__prescription__course", "previous_marked_by", "changed_by"
    )
    page = Paginator(changes, 20).get_page(request.GET.get("page"))
    return render(
        request,
        "correction_log.html",
        {"title": "Журнал исправлений", "section": "pets", "pet": pet, "page": page},
    )


def report_params(request):
    zone = request.GET.get("report_zone", request.view_zone)
    today = timezone.localdate(timezone=ZoneInfo(zone) if zone in ZONES else None)
    return {
        "report_zone": zone,
        "start_date": request.GET.get("start_date", (today - timedelta(days=29)).isoformat()),
        "end_date": request.GET.get("end_date", today.isoformat()),
        "course": request.GET.get("course", ""),
    }


def report_input(request, pk, params, *, with_filters=False):
    pet = get_object_or_404(Pet.objects.visible(request.user), pk=pk)
    form = ReportForm(params, pet=pet)
    if not form.is_valid():
        return pet, form, None
    try:
        data = get_report_data(
            pet, **form.cleaned_data, user=request.user, with_filters=with_filters
        )
    except Pet.DoesNotExist as exc:
        raise Http404 from exc
    except Course.DoesNotExist:
        form.add_error("course", form.fields["course"].error_messages["invalid_choice"])
        return pet, form, None
    if with_filters:
        form = ReportForm.from_report(data)
    return data.pet, form, data


@never_cache
@require_GET
def export(request, pk, extension):
    from .exports import FORMATS, download

    if extension not in FORMATS:
        raise Http404
    params = report_params(request)
    pet, form, data = report_input(request, pk, params)
    if data is None:
        if request.get_preferred_type(["application/json", "text/html"]) == "text/html":
            response = report_page(request, pet, form, params, data)
            response.status_code = 400
            return response
        error = form.errors.get(
            "report_zone", form.errors.get("course", ["Проверьте период и выбранный курс."])
        )[0]
        return JsonResponse({"error": error}, status=400)
    return download(summarize(data), extension)


@never_cache
def report(request, pk, printing=False):
    params = report_params(request)
    pet, form, data = report_input(request, pk, params, with_filters=not printing)
    return report_page(request, pet, form, params, data, printing=printing and data is not None)


def report_page(request, pet, form, params, data, *, printing=False):
    context = {
        "title": "Отчёт для ветеринара",
        "section": "reports",
        "pet": pet,
        "animals": data.animals if data else visible_pets(request.user),
        "printing": printing,
        "form": form,
        "switch_query": urlencode(
            {k: params[k] for k in ("start_date", "end_date", "report_zone")}
        ),
        "report_url": reverse("report", args=[pet.pk], query=params),
    }
    if data is not None:
        request.intake_as_of = data.as_of
        context.update(summarize(data))
    return render(request, "report.html", context)
