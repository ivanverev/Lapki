from calendar import monthrange
from datetime import timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from pets.models import Pet
from pets.views import visible_pets

from .forms import CalendarForm, MarkForm, ReportForm
from .models import Intake
from .services.reporting import build_report
from .services.schedule import mark, midnight


def accessible(user):
    return Intake.objects.filter(
        prescription__course__pet__in=Pet.objects.visible(user)
    ).select_related("prescription__course__pet", "marked_by")


def today(request):
    day = timezone.localdate()
    rows = list(
        accessible(request.user).filter(
            planned_at__gte=midnight(day), planned_at__lt=midnight(day + timedelta(days=1))
        )
    )
    due = sum(r.state == "due" for r in rows)
    taken = sum(r.status == "taken" for r in rows)
    total = sum(r.status != "cancelled" for r in rows)
    return render(
        request,
        "today.html",
        {
            "title": "Сегодня",
            "section": "today",
            "day": day,
            "rows": rows,
            "animals": list(visible_pets(request.user)),
            "due": due,
            "taken": taken,
            "total": total,
            "progress": round(100 * taken / total) if total else 0,
        },
    )


def calendar(request):
    params = request.GET.copy()
    params.setdefault("date", timezone.localdate().isoformat())
    params.setdefault("mode", "month")
    form = CalendarForm(params, user=request.user)
    context = {"title": "Календарь", "section": "calendar", "form": form}
    if form.is_valid():
        d = form.cleaned_data
        week = d["mode"] == "week"
        start = d["date"] - timedelta(days=d["date"].weekday() if week else 0)
        span = timedelta(days=7 if week else 1)
        month = d["mode"] == "month"
        today_date = timezone.localdate()
        focus = d["date"]
        if month:
            start = focus.replace(day=1)
            span = timedelta(days=monthrange(start.year, start.month)[1])
            if start == today_date.replace(day=1):
                focus = today_date
        first = start - timedelta(days=start.weekday()) if month else start
        stop = start + span
        if month:
            stop += timedelta(days=(-stop.weekday()) % 7)
        rows = accessible(request.user).filter(
            planned_at__gte=midnight(first), planned_at__lt=midnight(stop)
        )
        if d["pet"]:
            rows = rows.filter(prescription__course__pet=d["pet"])
        if d["course"]:
            rows = rows.filter(prescription__course=d["course"])
        if d["status"] in ("due", "upcoming"):
            due = Q(planned_at__lte=timezone.now())
            rows = rows.filter(due if d["status"] == "due" else ~due, status="planned")
        elif d["status"]:
            rows = rows.filter(status=d["status"])
        days = {start + timedelta(days=i): [] for i in range(span.days)}
        grid = (
            {first + timedelta(days=i): [] for i in range((stop - first).days)} if month else days
        )
        for row in rows:
            grid[timezone.localdate(row.planned_at)].append(row)

        def link(**changes):
            return "?" + urlencode({**params.dict(), **changes})

        context.update(
            month=month,
            month_url=link(mode="month"),
            this_week=link(mode="week", date=today_date),
            cells=[(day, link(mode="day", date=day), items) for day, items in grid.items()]
            if month
            else [],
            weeks=len(grid) // 7,
            week=week,
            start=start,
            end=start + span - timedelta(days=1),
            days=days,
            prev=link(date=(start - timedelta(days=1)).replace(day=1) if month else start - span),
            following=link(date=start + span),
            current=link(date=timezone.localdate()),
            day_url=link(mode="day"),
            week_url=link(mode="week", date=focus),
            now=timezone.localdate(),
        )
    return render(request, "calendar.html", context)


def intake(request, pk):
    row = get_object_or_404(accessible(request.user), pk=pk)
    back = request.GET.get("back", "/")
    if not url_has_allowed_host_and_scheme(
        back, {request.get_host()}, require_https=request.is_secure()
    ):
        back = "/"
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
            row.refresh_from_db()
            form = None
    if request.method == "POST" and row.marked_by_id:
        messages.info(request, "Этот приём уже отмечен. Сохранён первый результат.")
    return render(
        request,
        "intake.html",
        {"title": "Приём", "section": "calendar", "row": row, "form": form, "back": back},
    )


def report(request, pk, printing=False):
    pet = get_object_or_404(Pet.objects.visible(request.user), pk=pk)
    today = timezone.localdate()
    params = request.GET.copy()
    params.setdefault("start_date", (today - timedelta(days=29)).isoformat())
    params.setdefault("end_date", today.isoformat())
    form = ReportForm(params, pet=pet)
    context = {
        "title": "Отчёт для ветеринара",
        "section": "reports",
        "pet": pet,
        "animals": visible_pets(request.user),
        "printing": printing,
        "form": form,
        "other_url": reverse("report" if printing else "print_report", args=[pk])
        + "?"
        + params.urlencode(),
    }
    if form.is_valid():
        context.update(build_report(pet, **form.cleaned_data))
    return render(request, "report.html", context)
