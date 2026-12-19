import json
import secrets

from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import bot, delivery, telegram


def authorized(expected, value):
    return (
        telegram.configured()
        and telegram.valid_secret(expected)
        and settings.TELEGRAM_DISPATCH_SECRET != settings.TELEGRAM_WEBHOOK_SECRET
        and value.isascii()
        and secrets.compare_digest(expected, value)
    )


@login_not_required
@csrf_exempt
@require_POST
def webhook(request):
    if not authorized(
        settings.TELEGRAM_WEBHOOK_SECRET, request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    ):
        return HttpResponse(status=403)
    try:
        update = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return HttpResponse(status=400)
    bot.handle_update(update)
    return HttpResponse(status=204)


@login_not_required
@csrf_exempt
@require_POST
def dispatch(request):
    if not authorized(settings.TELEGRAM_DISPATCH_SECRET, request.headers.get("X-Lapki-Key", "")):
        return HttpResponse(status=403)
    delivery.dispatch(limit=10)
    return HttpResponse(status=204)
