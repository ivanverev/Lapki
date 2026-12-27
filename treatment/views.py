from datetime import timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from pets.models import Pet
from pets.queries import visible_pets

from .forms import CalendarForm, CorrectionForm, MarkForm, ReportForm
from .models import Intake, IntakeCorrection
from .services.calendar import accessible, calendar_data, daily_summary
from .services.reporting import build_report
from .services.schedule import correct_mark, mark


def today(request):
    context = daily_summary(request.user)
    animals = context["animals"]
    if context["pet_count"] == 1:
        target = reverse("observe", args=[animals[0].pk])
    else:
        target = reverse("diaries" if animals else "new_pet")
    context.update(title="Сегодня", section="today", observation_url=target)
    return render(request, "today.html", context)


def calendar(request):
    params = request.GET.copy()
    params.setdefault("date", timezone.localdate().isoformat())
    params.setdefault("mode", "month")
    form = CalendarForm(params, user=request.user)
    context = {"title": "Календарь", "section": "calendar", "form": form}
    if form.is_valid():
        context.update(calendar_data(request.user, form.cleaned_data, params.dict()))
    return render(request, "calendar.html", context)


def intake_back(request):
    back = request.GET.get("back", "/")
    if not url_has_allowed_host_and_scheme(
        back, {request.get_host()}, require_https=request.is_secure()
    ):
        return "/"
    return back


def intake(request, pk):
    row = get_object_or_404(
        Intake.objects.select_related("prescription__course__pet", "marked_by"),
        pk=pk,
        prescription__course__pet__in=Pet.objects.visible(request.user),
    )
    if row.prescription.course.deleted_at and (
        request.method == "POST" or row.status not in ("taken", "skipped")
    ):
        raise Http404
    back = intake_back(request)
    form = None
    if row.state == "due":
        form = MarkForm(
            request.POST if request.method == "POST" else None,
            initial={"status": "taken", "actual_at": timezone.localtime()},
        )
        if request.method == "POST" and form.is_valid():
            if mark(row.pk, request.user, **form.cleaned_data):
                messages.success(request, "Отметка сохранена.")
                return redirect(back)
            row = get_object_or_404(accessible(request.user), pk=pk)
            form = None
    if request.method == "POST" and row.marked_by_id:
        messages.info(request, "Этот приём уже отмечен. Повторная отправка ничего не изменила.")
    return intake_page(request, row, back, form=form)


def intake_page(request, row, back, *, form=None, correction=None):
    if correction is None and row.can_correct(request.user):
        correction = CorrectionForm(
            initial={"revision": row.revision, "status": row.status, "actual_at": row.actual_at}
        )
    history = (
        row.corrections.select_related("previous_marked_by", "changed_by") if row.revision else []
    )
    return render(
        request,
        "intake.html",
        {
            "title": "Приём",
            "section": "calendar",
            "row": row,
            "form": form,
            "back": back,
            "correction": correction,
            "history": history,
        },
    )


@require_POST
def correct_intake(request, pk):
    row = get_object_or_404(accessible(request.user), pk=pk)
    if not row.can_correct(request.user):
        raise Http404
    back = intake_back(request)
    form = CorrectionForm(request.POST)
    if form.is_valid():
        try:
            saved = correct_mark(pk, request.user, **form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            if saved:
                messages.success(request, "Отметка исправлена. Изменение сохранено в журнале.")
            else:
                messages.error(request, "Отметка уже изменилась. Проверьте текущий результат.")
            return redirect(reverse("intake", args=[pk], query={"back": back}))
    return intake_page(request, row, back, correction=form)


def archived_history(request, pk):
    pet = get_object_or_404(Pet.objects.visible(request.user), pk=pk)
    rows = (
        Intake.objects.filter(
            prescription__course__pet=pet,
            prescription__course__deleted_at__isnull=False,
            status__in=["taken", "skipped"],
        )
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
    today = timezone.localdate()
    params = request.GET.copy()
    params.setdefault("start_date", (today - timedelta(days=29)).isoformat())
    params.setdefault("end_date", today.isoformat())
    return params


@require_GET
def export(request, pk, extension):
    from .exports import FORMATS, download

    if extension not in FORMATS:
        raise Http404
    pet = get_object_or_404(Pet.objects.visible(request.user), pk=pk)
    form = ReportForm(report_params(request), pet=pet)
    if not form.is_valid():
        return JsonResponse({"error": "Проверьте период и выбранный курс."}, status=400)
    return download(pet, build_report(pet, **form.cleaned_data), extension)


def report(request, pk, printing=False):
    pet = get_object_or_404(Pet.objects.visible(request.user), pk=pk)
    params = report_params(request)
    form = ReportForm(params, pet=pet)
    context = {
        "export_query": params.urlencode(),
        "title": "Отчёт для ветеринара",
        "section": "reports",
        "pet": pet,
        "animals": visible_pets(request.user),
        "printing": printing,
        "form": form,
        "switch_query": urlencode({k: params[k] for k in ("start_date", "end_date")}),
        "other_url": reverse("report" if printing else "print_report", args=[pk])
        + "?"
        + params.urlencode(),
    }
    if form.is_valid():
        context.update(build_report(pet, **form.cleaned_data))
    return render(request, "report.html", context)
