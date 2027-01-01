import re
import secrets
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.debug import sensitive_variables

from pets.models import Pet, PetAccess

from .models import EnabledPeriod, Pairing, Reminder, TelegramAccount

PAIRING_TTL = timedelta(minutes=10)
EXPIRED = "Срок ссылки истёк или код уже использован. Создайте новую ссылку."
PETS_CHANGED = "Список питомцев изменился. Проверьте выбор."


def digest(value):
    return salted_hmac("reminders.pairing", value, algorithm="sha256").hexdigest()


@sensitive_variables("token")
def start_pairing(user):
    token = secrets.token_urlsafe(24)
    Pairing.objects.update_or_create(
        user=user,
        defaults={
            "token_hash": digest(token),
            "expires_at": timezone.now() + PAIRING_TTL,
            "chat_id": None,
            "username": "",
            "code_hash": "",
            "attempts": 0,
        },
    )
    return token


@transaction.atomic
def claim(token, chat_id, username):
    if not re.fullmatch(r"[A-Za-z0-9_-]{32}", token):
        return None
    pair = (
        Pairing.objects.select_for_update()
        .filter(
            token_hash=digest(token),
            expires_at__gt=timezone.now(),
            user__is_active=True,
        )
        .first()
    )
    if (
        not pair
        or pair.chat_id not in (None, chat_id)
        or TelegramAccount.objects.filter(chat_id=chat_id).exists()
    ):
        return None
    code = f"{secrets.randbelow(1_000_000):06}"
    if constant_time_compare(pair.code_hash, digest(pair.token_hash + code)):
        code = f"{(int(code) + 1) % 1000000:06}"
    pair.chat_id = chat_id
    pair.username = username[:64]
    pair.code_hash = digest(pair.token_hash + code)
    pair.save(update_fields=["chat_id", "username", "code_hash"])
    return code


@transaction.atomic
@sensitive_variables("token", "code", "pair", "account")
def confirm(user, token, code, pet_ids):
    pair = (
        Pairing.objects.select_for_update()
        .filter(user=user, token_hash=digest(token), expires_at__gt=timezone.now())
        .first()
    )
    if not pair:
        return EXPIRED
    if not pair.chat_id:
        return "Сначала откройте бота по ссылке и нажмите «Запустить»."
    if not constant_time_compare(pair.code_hash, digest(pair.token_hash + code)):
        pair.attempts += 1
        if pair.attempts >= 5:
            pair.delete()
            return "Слишком много попыток. Создайте новую ссылку."
        pair.save(update_fields=["attempts"])
        return "Код не подошёл. Сверьте шесть цифр в сообщении от бота."
    try:
        with transaction.atomic():
            account = TelegramAccount.objects.create(
                user=user, chat_id=pair.chat_id, username=pair.username
            )
    except IntegrityError:
        pair.delete()
        return "Один из аккаунтов уже подключён. Сначала отключите прежнюю связь."
    if not set_subscriptions(account, pet_ids):
        # Roll back the new account and keep the link usable for a corrected selection.
        transaction.set_rollback(True)
        return PETS_CHANGED
    pair.delete()
    return None


@transaction.atomic
def set_subscriptions(account, pet_ids):
    # The chat can be disconnected between reading the form and saving its selection.
    current = TelegramAccount.objects.select_for_update().filter(
        pk=account.pk, user_id=account.user_id
    )
    if not current.exists():
        return False
    selected = {int(pk) for pk in pet_ids}
    visible = Pet.objects.visible(account.user_id).filter(pk__in=selected)
    pets = Pet.objects.select_for_update().filter(pk__in=visible.values("pk"))
    shared = {pet.pk for pet in pets if pet.owner_id != account.user_id}
    grants = PetAccess.objects.select_for_update().filter(
        user_id=account.user_id, pet_id__in=shared
    )
    access = {grant.pet_id: grant for grant in grants}
    # Validate the entire selection before removing any subscriptions or family rules.
    if len(pets) != len(selected) or access.keys() != shared:
        return False
    existing = account.subscriptions
    existing.exclude(pet_id__in=selected).delete()
    by_pet = {s.pet_id: s for s in existing.select_for_update()}
    for pk in selected:
        grant = access.get(pk)
        sub = by_pet.get(pk)
        if sub:
            if sub.access_id == (grant.pk if grant else None):
                continue
            # A change in entitlement starts a new delivery period. Old jobs
            # and roles must not follow the user into the new subscription.
            sub.delete()
        existing.create(pet_id=pk, access=grant)
    return True


@transaction.atomic
def set_enabled(account, enabled, *, blocked=False, from_site=False):
    current = TelegramAccount.objects.select_for_update().filter(pk=account.pk).first()
    if not current:
        return False
    # A site toggle cannot confirm that Telegram accepts messages again.
    if enabled and from_site and current.blocked:
        return False
    now = timezone.now()
    if not enabled and current.enabled_since and current.enabled_since < now:
        EnabledPeriod.objects.create(
            account=current, started_at=current.enabled_since, ended_at=now
        )
    account.enabled_since = (current.enabled_since or now) if enabled else None
    account.blocked = blocked or (current.blocked and not enabled)
    TelegramAccount.objects.filter(pk=account.pk).update(
        enabled_since=account.enabled_since, blocked=account.blocked
    )
    return True


@transaction.atomic
def set_repeat(account, minutes, automatic):
    if not TelegramAccount.objects.filter(pk=account.pk).update(
        repeat_minutes=minutes, auto_repeat=automatic
    ):
        return False
    account.repeat_minutes, account.auto_repeat = minutes, automatic
    if not automatic:
        Reminder.objects.filter(
            subscription__account=account, automatic=True, state=Reminder.State.PENDING
        ).delete()
    return True


def active_pets(account):
    return Pet.objects.visible(account.user_id).filter(subscriptions__account=account)
