from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import F, Min, Q
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods

from pets.models import Pet
from treatment.services.calendar import accessible, request_time

from . import accounts, delivery, diagnostics, digests, telegram
from .forms import (
    ACCOUNT_CHANGED,
    ConfirmForm,
    DigestForm,
    RepeatForm,
    SettingsActionForm,
    SubscriptionForm,
)
from .messages import connection_test
from .models import Digest, DispatchStatus, Pairing, Reminder, TelegramAccount
from .timing import GRACE

SESSION_KEY = "telegram_start"
SELECTION_KEY = "telegram_selected_pets"


@sensitive_variables()
def test_message(request, account):
    now = timezone.now()
    current = TelegramAccount.objects.filter(pk=account.pk, user=request.user)
    allowed = Q(last_test_at=None) | Q(last_test_at__lte=now - timedelta(minutes=1))
    if not current.filter(allowed).update(last_test_at=now):
        if current.exists():
            messages.info(request, "Проверку можно повторить через минуту.")
        else:
            messages.error(request, ACCOUNT_CHANGED)
        return
    try:
        telegram.send(account.chat_id, *connection_test())
    except telegram.TelegramError as error:
        if error.status == 403:
            accounts.set_enabled(account, False, blocked=True)
        messages.error(request, "Не удалось отправить сообщение. Проверьте доступ к боту.")
    else:
        if account.blocked:
            current.filter(blocked=True).update(blocked=False)
            messages.success(request, "Связь восстановлена. Теперь возобновите напоминания.")
        else:
            messages.success(request, "Проверочное сообщение отправлено в Telegram.")


@sensitive_variables()
def change(request, account, token):
    """Return a bound form for correction or None for a redirect."""
    command = SettingsActionForm(request.POST, request.FILES, account=account)
    if not command.is_valid():
        for errors in command.errors.values():
            messages.error(request, errors[0])
        return
    action = command.cleaned_data["action"]
    if action == "disconnect":
        deleted, _ = TelegramAccount.objects.filter(pk=account.pk, user=request.user).delete()
        if deleted:
            messages.success(request, "Telegram отключён. История приёмов сохранена.")
        else:
            messages.error(request, ACCOUNT_CHANGED)
    elif action == "cancel":
        deleted, _ = Pairing.objects.filter(
            user=request.user, token_hash=accounts.digest(token)
        ).delete()
        if not deleted:
            messages.error(request, accounts.EXPIRED)
        request.session.pop(SESSION_KEY, None)
        request.session.pop(SELECTION_KEY, None)
    elif action == "repeat":
        form = RepeatForm(request.POST, instance=account)
        if not form.is_valid():
            return form
        if accounts.set_repeat(
            account, form.cleaned_data["repeat_minutes"], form.cleaned_data["auto_repeat"]
        ):
            messages.success(request, "Настройки повтора сохранены.")
        else:
            messages.error(request, ACCOUNT_CHANGED)
    elif action == "digests":
        form = DigestForm(request.POST, instance=account)
        if not form.is_valid():
            return form
        if digests.update_times(
            account, request.user, request.POST.get("digest_version", ""), form.cleaned_data
        ):
            messages.success(request, "Время уведомлений сохранено.")
        else:
            messages.error(
                request, "Настройки сводок изменились. Проверьте текущее время и повторите выбор."
            )
    elif not telegram.configured():
        messages.error(request, "Бот ещё не настроен.")
    elif action == "connect":
        request.session[SESSION_KEY] = accounts.start_pairing(request.user)
        request.session.pop(SELECTION_KEY, None)
    elif action in ("confirm", "save"):
        form_class = ConfirmForm if action == "confirm" else SubscriptionForm
        form = form_class(request.POST, user=request.user)
        if not form.is_valid():
            return form
        selected = form.cleaned_data["pet"]
        if action == "confirm":
            error = accounts.confirm(request.user, token, form.cleaned_data["code"], selected)
            if error:
                request.session[SELECTION_KEY] = selected
                messages.error(request, error)
                return
            request.session.pop(SESSION_KEY, None)
            request.session.pop(SELECTION_KEY, None)
            messages.success(
                request,
                "Telegram подключён. В чате нажмите «Проверить подключение», чтобы открыть меню.",
            )
        elif accounts.set_subscriptions(account, selected):
            messages.success(request, "Выбор питомцев сохранён.")
        elif TelegramAccount.objects.filter(pk=account.pk, user=request.user).exists():
            form.add_error("pet", accounts.PETS_CHANGED)
            return form
        else:
            messages.error(request, ACCOUNT_CHANGED)
    elif action in ("pause", "resume"):
        if not accounts.set_enabled(account, action == "resume", from_site=True):
            if TelegramAccount.objects.filter(
                pk=account.pk, user=request.user, blocked=True
            ).exists():
                messages.error(request, "Проверьте связь с ботом перед возобновлением.")
            else:
                messages.error(request, ACCOUNT_CHANGED)
            return
        messages.success(
            request, "Напоминания включены." if account.enabled_since else "Напоминания на паузе."
        )
    elif action == "test":
        test_message(request, account)


def uncertain_period(account, selected, status, now):
    """Only warn about an unknown interval if there are unaccounted events in it."""
    start = account.subscriptions.filter(pet_id__in=selected).aggregate(at=Min("started_at"))["at"]
    cutoff = now - GRACE
    if not start or start >= cutoff:
        return None
    first_enabled = account.enabledperiod_set.aggregate(at=Min("started_at"))["at"]
    known_from = first_enabled or account.enabled_since or cutoff
    first_run = status.history_start if status and status.checked_at else cutoff
    stop = min(cutoff, max(known_from, first_run or start))
    if (
        start < stop
        and delivery.unqueued(now, include_expired=True)
        .filter(
            account_id=account.pk,
            prescription__course__pet_id__in=selected,
            planned_at__gte=start,
            planned_at__lt=stop,
            due__lt=cutoff,
        )
        .exists()
    ):
        return start, stop
    return None


@sensitive_post_parameters()
@sensitive_variables()
@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def reminders(request):
    account = TelegramAccount.objects.filter(user=request.user).first()
    token = request.session.get(SESSION_KEY, "")
    invalid = None
    if request.method == "POST":
        invalid = change(request, account, token)
        if invalid is None:
            return redirect("reminders")

    pets = list(
        Pet.objects.visible(request.user).select_related(
            "family_rule__responsible__account__user",
            "family_rule__responsible__access",
            "family_rule__backup__account__user",
            "family_rule__backup__access",
            "family_cancellation",
        )
    )
    now = request_time(request)
    pair = None
    if token and not account:
        pair = Pairing.objects.filter(
            user=request.user, token_hash=accounts.digest(token), expires_at__gt=now
        ).first()
    bot_url = f"https://t.me/{settings.TELEGRAM_BOT_USERNAME}"
    selected = request.session.get(SELECTION_KEY, [pet.pk for pet in pets])
    upcoming = []
    warning = ""
    history = last_sent = completed = None
    expired = uncertain = recovering = None
    if account:
        selected = set(account.subscriptions.values_list("pet_id", flat=True)) & {
            p.pk for p in pets
        }
        status = DispatchStatus.objects.filter(bot=settings.TELEGRAM_BOT_USERNAME).first()
        personal = Reminder.objects.filter(
            subscription__account=account,
            subscription__pet_id__in=selected,
            intake__prescription__course__pet_id=F("subscription__pet_id"),
            intake__prescription__course__deleted_at=None,
        )
        summaries = Digest.objects.filter(account=account)
        history = diagnostics.history_page(personal, summaries, request.GET.get("history"))
        last_sent = diagnostics.last_accepted(personal, summaries)
        completed = status.completed_at if status else None
        missed = (
            personal.filter(state=Reminder.State.EXPIRED, sent_at=None)
            .select_related("intake__prescription__course__pet")
            .order_by("-due_at", "-pk")
        )
        expired = Paginator(missed, 10).get_page(request.GET.get("missed"))
        uncertain = uncertain_period(account, selected, status, now)
        if (
            selected
            and status
            and status.recovery_from
            and status.checked_at
            and status.recovery_from < status.checked_at
        ):
            recovering = True
        if account.enabled_since:
            warning = diagnostics.scheduler_warning(status, now)
            if (
                not warning
                and personal.filter(
                    state=Reminder.State.FAILED,
                    sent_at=None,
                    due_at__gte=max(account.enabled_since, now - timedelta(days=1)),
                    intake__status="planned",
                ).exists()
            ):
                warning = (
                    "За последние сутки не удалось отправить напоминание. Проверьте календарь."
                )
            upcoming = (
                accessible(request.user)
                .upcoming(now)
                .filter(prescription__course__pet_id__in=selected, prescription__closed_at=None)[:3]
            )
    if isinstance(invalid, ConfirmForm) and not pair:
        messages.error(request, accounts.EXPIRED)
        return redirect("reminders")

    repeat_form = invalid if isinstance(invalid, RepeatForm) else RepeatForm(instance=account)
    digest_form = invalid if isinstance(invalid, DigestForm) else DigestForm(instance=account)
    if isinstance(invalid, SubscriptionForm):
        subscription_form = invalid
        requested = set(invalid["pet"].value())
        checked = {pet.pk for pet in pets if str(pet.pk) in requested}
    else:
        form_class = SubscriptionForm if account else ConfirmForm
        subscription_form = form_class(user=request.user, initial={"pet": selected})
        checked = selected
    return render(
        request,
        "reminders.html",
        {
            "title": "Напоминания",
            "section": "reminders",
            "configured": telegram.configured(),
            "account": account,
            "repeat_form": repeat_form,
            "digest_form": digest_form,
            "digest_version": request.POST.get("digest_version", "")
            if isinstance(invalid, DigestForm)
            else digests.settings_version(account)
            if account
            else "",
            "subscription_form": subscription_form,
            "checked": checked,
            "warning": warning,
            "history": history,
            "digest_uncertain": account and diagnostics.digest_uncertain(account, status, now),
            "last_sent": last_sent,
            "completed": completed,
            "expired": expired,
            "uncertain": uncertain,
            "recovering": recovering,
            "pair": pair,
            "pets": pets,
            "selected": selected,
            "upcoming": upcoming,
            "bot_url": bot_url,
            "start_url": f"{bot_url}?start={token}" if pair else "",
            "bot_username": settings.TELEGRAM_BOT_USERNAME,
        },
    )
