"""Small Bot API client. Never put request URLs, responses or credentials in logs."""

import json
import re
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.conf import settings
from django.urls import reverse


class TelegramError(Exception):
    def __init__(self, status=0, retry_after=0):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"Telegram API · {status or 'нет ответа'}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def configured():
    return bool(
        settings.TELEGRAM_BOT_TOKEN
        and re.fullmatch(r"[a-zA-Z0-9_]{5,32}", settings.TELEGRAM_BOT_USERNAME)
    )


def valid_secret(value):
    return bool(re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", value))


def site_url(view, *args):
    base = settings.LAPKI_SITE_URL
    parts = urlsplit(base)
    if parts.scheme != "https" or not parts.hostname or parts.netloc.lower() != parts.hostname:
        return ""
    if parts.path or parts.query or parts.fragment:
        return ""
    return base + reverse(view, args=args)


def call(method, *, request_timeout=8, **params):
    if not configured():
        raise TelegramError(401)
    request = Request(
        f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/{method}",
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    status = 0
    try:
        try:
            response = build_opener(NoRedirect).open(request, timeout=request_timeout)
        except HTTPError as exc:
            status = exc.code
            response = exc
        with response:
            data = json.load(response)
    except (OSError, HTTPException, ValueError):
        raise TelegramError(status) from None
    if not isinstance(data, dict):
        raise TelegramError(status)
    if not data.get("ok") or "result" not in data:
        if method == "editMessageText" and "message is not modified" in data.get("description", ""):
            return True
        raise TelegramError(
            data.get("error_code", status), data.get("parameters", {}).get("retry_after", 0)
        )
    return data["result"]


def send(chat_id, text, buttons=None):
    params = {"reply_markup": {"inline_keyboard": buttons}} if buttons else {}
    return call(
        "sendMessage",
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        link_preview_options={"is_disabled": True},
        **params,
    )


def edit(chat_id, message_id, text, buttons=None):
    return call(
        "editMessageText",
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        parse_mode="HTML",
        link_preview_options={"is_disabled": True},
        reply_markup={"inline_keyboard": buttons or []},
    )
