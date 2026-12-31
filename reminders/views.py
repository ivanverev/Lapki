from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import F, Min, Q
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from pets.models import Pet
from treatment.services.calendar import accessible

from . import accounts, delivery, telegram
from .forms import DigestForm, RepeatForm
from .messages import connection_test
from .models import DispatchStatus, Pairing, Reminder, TelegramAccount
from .timing import GRACE

SESSION_KEY = "telegram_start"
SELECTION_KEY = "telegram_selected_pets"
ACCOUNT_CHANGED = "Подключение Telegram изменилось. Проверьте текущие настройки."


def test_message(request, account):
    now = timezone.now()
    allowed = TelegramAccount.objects.filter(pk=account.pk).filter(
        Q(last_test_at=None) | Q(last_test_at__lt=now - timedelta(minutes=1))
    )
    if not allowed.update(last_test_at=now):
        messages.info(request, "Проверку можно повторить через минуту.")
        return
    try:
        telegram.send(account.chat_id, *connection_test())
    except telegram.TelegramError as error:
        if error.status == 403:
            accounts.set_enabled(account, False, blocked=True)
        messages.error(request, "Не удалось отправить сообщение. Проверьте доступ к боту.")
    else:
        if account.blocked:
            TelegramAccount.objects.filter(pk=account.pk, blocked=True).update(blocked=False)
            messages.success(request, "Связь восстановлена. Теперь возобновите напоминания.")
        else:
            messages.success(request, "Проверочное сообщение отправлено в Telegram.")


def change(request, account, pets, token):
    action = request.POST.get("action")
    previous = request.POST.get("account_id")
    if previous is not None and (not account or previous != str(account.pk)):
        messages.error(request, ACCOUNT_CHANGED)
        return
    if action == "disconnect" and account:
        account.delete()
        messages.success(request, "Telegram отключён. История приёмов сохранена.")
        return
    if action == "cancel":
        Pairing.objects.filter(user=request.user, token_hash=accounts.digest(token)).delete()
        request.session.pop(SESSION_KEY, None)
        request.session.pop(SELECTION_KEY, None)
        return
    if not telegram.configured():
        messages.error(request, "Бот ещё не настроен.")
        return
    if action == "connect" and not account:
        request.session[SESSION_KEY] = accounts.start_pairing(request.user)
        request.session.pop(SELECTION_KEY, None)
    elif action in ("confirm", "save"):
        selected = set(request.POST.getlist("pet"))
        if not selected.issubset({str(p.pk) for p in pets}):
            messages.error(request, "Список питомцев изменился. Проверьте выбор.")
            return
        if action == "confirm" and not account:
            error = accounts.confirm(
                request.user, token, request.POST.get("code", "").strip(), selected
            )
            if error:
                request.session[SELECTION_KEY] = [int(pk) for pk in selected]
                messages.error(request, error)
                return
            request.session.pop(SESSION_KEY, None)
            request.session.pop(SELECTION_KEY, None)
            messages.success(
                request,
                "Telegram подключён. В чате нажмите «Проверить подключение», чтобы открыть меню.",
            )
        elif action == "save" and account:
            if accounts.set_subscriptions(account, selected):
                messages.success(request, "Выбор питомцев сохранён.")
            else:
                messages.error(request, ACCOUNT_CHANGED)
    elif action in ("pause", "resume") and account:
        if not accounts.set_enabled(account, action == "resume", from_site=True):
            messages.error(request, "Проверьте связь с ботом перед возобновлением.")
            return
        messages.success(
            request, "Напоминания включены." if account.enabled_since else "Напоминания на паузе."
        )
    elif action == "test" and account:
        test_message(request, account)


def uncertain_period(account, selected, status, now):
    """Only warn about an unknown interval if there are unaccounted events in it."""
    start = account.subscriptions.filter(pet_id__in=selected).aggregate(at=Min("started_at"))["at"]
    cutoff = now - GRACE
    if not start or start >= cutoff:
        return None
    first_enabled = account.enabledperiod_set.aggregate(at=Min("started_at"))["at"]
    known_from = first_enabled or account.enabled_since or cutoff
    first_run = status.history_start if status else cutoff
    stop = min(cutoff, max(known_from, first_run or start))
    if (
        start < stop
        and delivery.unqueued()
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


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def reminders(request):
    account = TelegramAccount.objects.filter(user=request.user).first()
    pets = list(
        Pet.objects.visible(request.user).select_related(
            "family_rule__responsible__account__user",
            "family_rule__responsible__access",
            "family_rule__backup__account__user",
            "family_rule__backup__access",
            "family_cancellation",
        )
    )
    token = request.session.get(SESSION_KEY, "")
    repeat_form = RepeatForm(instance=account)
    digest_form = DigestForm(instance=account)
    action = request.POST.get("action")
    if request.method == "POST" and action in ("repeat", "digests"):
        if not account or request.POST.get("account_id") != str(account.pk):
            messages.error(request, ACCOUNT_CHANGED)
            return redirect("reminders")
        if action == "repeat":
            repeat_form = RepeatForm(request.POST, instance=account)
            if repeat_form.is_valid():
                if accounts.set_repeat(account, account.repeat_minutes, account.auto_repeat):
                    messages.success(request, "Настройки повтора сохранены.")
                else:
                    messages.error(request, ACCOUNT_CHANGED)
                return redirect("reminders")
        else:
            digest_form = DigestForm(request.POST, instance=account)
            if digest_form.is_valid():
                if TelegramAccount.objects.filter(pk=account.pk).update(**digest_form.cleaned_data):
                    messages.success(request, "Время уведомлений сохранено.")
                else:
                    messages.error(request, ACCOUNT_CHANGED)
                return redirect("reminders")
    elif request.method == "POST":
        change(request, account, pets, token)
        return redirect("reminders")

    now = timezone.now()
    pair = None
    if token and not account:
        pair = Pairing.objects.filter(
            user=request.user, token_hash=accounts.digest(token), expires_at__gt=now
        ).first()
    bot_url = f"https://t.me/{settings.TELEGRAM_BOT_USERNAME}"
    selected = request.session.get(SELECTION_KEY, [pet.pk for pet in pets])
    upcoming = []
    warning = ""
    expired = uncertain = recovering = None
    if account:
        selected = set(account.subscriptions.values_list("pet_id", flat=True)) & {
            p.pk for p in pets
        }
        status = DispatchStatus.objects.filter(bot=settings.TELEGRAM_BOT_USERNAME).first()
        history = Reminder.objects.filter(
            subscription__account=account,
            subscription__pet_id__in=selected,
            intake__prescription__course__pet_id=F("subscription__pet_id"),
            intake__prescription__course__deleted_at=None,
            sent_at=None,
        )
        missed = (
            history.filter(state=Reminder.State.EXPIRED)
            .select_related("intake__prescription__course__pet")
            .order_by("-due_at", "-pk")
        )
        expired = Paginator(missed, 10).get_page(request.GET.get("missed"))
        uncertain = uncertain_period(account, selected, status, now)
        if (
            selected
            and status
            and status.recovery_from
            and status.recovery_from < status.checked_at
        ):
            recovering = status
        if account.enabled_since:
            if not status or status.checked_at < now - timedelta(minutes=3):
                warning = (
                    "Рассылка не запускалась последние 3 минуты. Пока сверяйтесь с календарём."
                )
            elif history.filter(
                state=Reminder.State.FAILED,
                due_at__gte=max(account.enabled_since, now - timedelta(days=1)),
                intake__status="planned",
            ).exists():
                warning = (
                    "За последние сутки не удалось отправить напоминание. Проверьте календарь."
                )
            upcoming = accessible(request.user).filter(
                prescription__course__pet_id__in=selected,
                status="planned",
                planned_at__gt=now,
                prescription__published_at__isnull=False,
                prescription__closed_at=None,
            )[:3]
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
            "warning": warning,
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
