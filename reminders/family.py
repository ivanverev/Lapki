"""Only the pet owner can assign roles, and only to subscribers of this pet."""

from django.contrib import messages
from django.core.signing import Signer
from django.db import transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import telegram
from .forms import FamilyActionForm, FamilyForm
from .models import FamilyCancellation, FamilyRule, Subscription


def members_for(pet):
    return (
        Subscription.objects.filter(
            Q(account__user_id=pet.owner_id)
            | Q(access__pet_id=pet.pk, access__user_id=F("account__user_id")),
            pet=pet,
            account__user__is_active=True,
            account__blocked=False,
            account__enabled_since__isnull=False,
        )
        .select_related("account__user")
        .order_by("account__user__username")
    )


def channel_statuses(pet):
    subscriptions = {
        sub.account.user_id: sub
        for sub in pet.subscriptions.select_related("account__user", "access")
    }
    users = [pet.owner, *(member.user for member in pet.access.select_related("user"))]
    for user in users:
        sub = subscriptions.get(user.pk)
        if not user.is_active:
            reason = "Учётная запись неактивна"
        elif not sub:
            reason = "Нет подписки на питомца"
        else:
            reason = sub.unavailable_reason(pet)
        yield user.get_username(), reason


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
@transaction.atomic
def family_settings(request, pk):
    pet = get_object_or_404(request.user.pets.select_for_update(), pk=pk)
    rule = (
        FamilyRule.objects.select_related(
            "pet",
            "responsible__account__user",
            "responsible__access",
            "backup__account__user",
            "backup__access",
        )
        .filter(pet=pet)
        .first()
    )
    state = (
        (rule.pk, rule.responsible_id, rule.backup_id, rule.delay_minutes, rule.started_at)
        if rule
        else None
    )
    version = Signer(salt="family.rule").signature(str((pet.pk, pet.owner_id, state)))
    conflict = False
    if request.method == "POST":
        command = FamilyActionForm(request.POST, request.FILES)
        if not command.is_valid():
            for errors in command.errors.values():
                messages.error(request, errors[0])
            return redirect("family_settings", pk=pk)
        conflict = request.POST.get("rule_version") != version
        if conflict:
            messages.error(
                request, "Настройки уже изменились. Проверьте текущие роли и повторите действие."
            )
        elif command.cleaned_data["action"] == "disable":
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
        request.POST if request.method == "POST" and not conflict else None,
        initial=initial,
        members=members,
    )
    if request.method == "POST" and form.is_valid():
        # Re-read both participants before deleting the previous rule.
        chosen = [form.cleaned_data[key].pk for key in ("responsible", "backup")]
        current = members_for(pet).select_for_update().filter(pk__in=chosen)
        if len(current) != 2:
            form.add_error(None, "Доступность участников изменилась. Проверьте обе роли.")
        elif form.has_changed():
            # Replacing a rule also invalidates queued alerts addressed by the old rule.
            if rule:
                rule.delete()
            FamilyRule.objects.create(pet=pet, started_at=timezone.now(), **form.cleaned_data)
            FamilyCancellation.objects.filter(pet=pet).delete()
        if not form.errors:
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
            "rule_version": version,
            "can_assign": members.count() >= 2,
            "channels": channel_statuses(pet),
            "configured": telegram.configured(),
            "back": reverse("reminders"),
        },
        status=409 if conflict else 200,
    )
