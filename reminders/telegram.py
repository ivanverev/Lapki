"""Small Bot API client. Never put request URLs, responses or credentials in logs."""

import json
import re
from functools import cache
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


@cache
def _opener():
    # Reuse the HTTPS handler and its TLS context, never requests or responses.
    return build_opener(NoRedirect)


def configured():
    return bool(
        settings.TELEGRAM_BOT_TOKEN
        and re.fullmatch(r"[a-zA-Z0-9_]{5,32}", settings.TELEGRAM_BOT_USERNAME)
    )


def valid_secret(value):
    return bool(re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", value))


def valid_id(value):
    return type(value) is int and 0 <= value < 2**63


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
        data=json.dumps(params, ensure_ascii=False, separators=(",", ":")).encode(),
        headers={"Content-Type": "application/json"},
    )
    status = 0
    try:
        try:
            response = _opener().open(request, timeout=request_timeout)
        except HTTPError as exc:
            status = exc.code
            response = exc
        with response:
            data = json.load(response)
    except (OSError, HTTPException, ValueError):
        raise TelegramError(status) from None
    if not isinstance(data, dict):
        raise TelegramError(status)
    if data.get("ok") is not True or "result" not in data:
        description = data.get("description")
        if (
            method == "editMessageText"
            and isinstance(description, str)
            and "message is not modified" in description
        ):
            return True
        code = data.get("error_code")
        parameters = data.get("parameters")
        retry = parameters.get("retry_after") if isinstance(parameters, dict) else None
        if type(retry) is not int or not 0 <= retry < 2**31:
            retry = 0
        raise TelegramError(code if type(code) is int else status, retry)
    return data["result"]


def send(chat_id, text, buttons=None):
    params = {"reply_markup": {"inline_keyboard": buttons}} if buttons else {}
    result = call(
        "sendMessage",
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        link_preview_options={"is_disabled": True},
        **params,
    )
    if not isinstance(result, dict) or not valid_id(result.get("message_id")):
        raise TelegramError()
    return result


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
