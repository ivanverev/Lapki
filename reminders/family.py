"""Only the pet owner can assign roles, and only to subscribers of this pet."""

from django.contrib import messages
from django.db import transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .forms import FamilyForm
from .models import FamilyRule, Subscription


def members_for(pet):
    return (
        Subscription.objects.filter(
            Q(account__user_id=pet.owner_id)
            | Q(access__pet_id=pet.pk, access__user_id=F("account__user_id")),
            pet=pet,
            account__user__is_active=True,
        )
        .select_related("account__user")
        .order_by("account__user__username")
    )


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
@transaction.atomic
def family_settings(request, pk):
    pet = get_object_or_404(request.user.pets.select_for_update(), pk=pk)
    rule = FamilyRule.objects.filter(pet=pet).first()
    if request.method == "POST" and request.POST.get("action") == "disable":
        if rule:
            rule.delete()
        messages.success(request, "Семейное уведомление отключено.")
        return redirect("reminders")
    members = members_for(pet)
    initial = {}
    if rule:
        initial = {
            "responsible": rule.responsible_id,
            "backup": rule.backup_id,
            "delay_minutes": rule.delay_minutes,
        }
    form = FamilyForm(
        request.POST if request.method == "POST" else None,
        initial=initial,
        members=members,
    )
    if request.method == "POST" and form.is_valid():
        if form.has_changed():
            # Replacing a rule also invalidates queued alerts addressed by the old rule.
            if rule:
                rule.delete()
            FamilyRule.objects.create(pet=pet, started_at=timezone.now(), **form.cleaned_data)
        messages.success(request, "Семейное уведомление сохранено.")
        return redirect("reminders")
    return render(
        request,
        "family_alert.html",
        {
            "title": "Семейное уведомление",
            "section": "reminders",
            "form": form,
            "pet": pet,
            "rule": rule,
            "can_assign": members.count() >= 2,
            "back": reverse("reminders"),
        },
    )
