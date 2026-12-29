import json
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .normalize import RegistryError

URL = "https://galen.vetrf.ru/list/pagedList"
PAGE_SIZE = 15
MAX_BYTES = 8 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def retry_delay(header, attempt):
    delay = 2 ** (attempt + 1)
    if header:
        try:
            if header.isdecimal():
                seconds = int(header)
            else:
                seconds = (parsedate_to_datetime(header) - datetime.now(UTC)).total_seconds()
            delay = max(delay, seconds)
        except (ValueError, TypeError, OverflowError):
            pass
    if delay > 120:
        raise RegistryError("Сервер просит длительную паузу. Повторите запуск позднее.")
    return delay


def fetch(page, *, interactive=False):
    body = {
        "pageDetails": {"itemsPerPage": PAGE_SIZE, "pageNumber": page},
        "productType": "pharm",
        "entryType": "registry",
        "sortOrders": [{"field": "ph_startValidityDate", "asc": False}],
        "extendedQuery": {},
    }
    request = Request(
        URL,
        json.dumps(body).encode(),
        {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "Lapki/1.0",
        },
    )
    client = build_opener(NoRedirect())
    attempts = 1 if interactive else 3
    for attempt in range(attempts):
        retry_after = None
        try:
            with client.open(request, timeout=10 if interactive else 20) as response:
                if (
                    response.status != 200
                    or response.headers.get_content_type() != "application/json"
                ):
                    raise RegistryError("Вместо JSON получен неожиданный ответ.")
                raw = response.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    raise RegistryError("Превышен размер ответа реестра.")
                return json.loads(raw.decode("utf-8-sig"))
        except (ValueError, RecursionError) as exc:
            raise RegistryError("Гален вернул некорректный JSON.") from exc
        except HTTPError as exc:
            exc.close()
            reason = f"HTTP {exc.code}"
            if exc.code != 429 and not 500 <= exc.code <= 599:
                raise RegistryError(reason) from exc
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
        except (OSError, URLError, HTTPException) as exc:
            reason = f"Ошибка соединения ({getattr(exc, 'reason', type(exc).__name__)})"
        if interactive:
            raise RegistryError(reason)
        if attempt < attempts - 1:
            time.sleep(retry_delay(retry_after, attempt))
    raise RegistryError(f"{reason} после трёх попыток.")


def validate_page(data, page, total):
    keys = ("itemCount", "pageNumber", "lastPageNumber", "itemPerPage")
    if not isinstance(data, dict) or any(type(data.get(k)) is not int for k in keys):
        raise RegistryError("Неверная структура страницы.")
    count = data["itemCount"]
    last = (count + PAGE_SIZE - 1) // PAGE_SIZE
    if (
        not 0 < count <= 15000
        or not 1 <= page <= last
        or (total and count != total)
        or data["pageNumber"] != page
        or data["lastPageNumber"] != last
        or data["itemPerPage"] != PAGE_SIZE
    ):
        raise RegistryError("Изменились параметры выдачи или нарушена пагинация.")
    items = data.get("itemList")
    if not isinstance(items, list) or len(items) != min(PAGE_SIZE, count - (page - 1) * PAGE_SIZE):
        raise RegistryError("Неполная страница реестра.")
    return count, last, items
