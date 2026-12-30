import hashlib
from threading import Lock
from urllib.error import HTTPError

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .discovery import CandidateSearch
from .downloads import PhotoLoader, layouts, reviewed
from .models import Medication
from .photos import photo_for, photo_index, signature
from .sources import READ_ERRORS

# One remote lookup per web process. Browsers retry only while the card is visible.
_busy = Lock()
_loader = PhotoLoader()
_search = CandidateSearch()


def miss_key(item):
    version = f"{item.external_uuid}:{signature(item)}:{item.layouts}"
    return "medication:miss:" + hashlib.sha256(version.encode()).hexdigest()


def can_lookup(item):
    return settings.MEDICATION_AUTO_PHOTOS and item.from_registry and not cache.get(miss_key(item))


def find_photo(item):
    if reviewed(item) or layouts(item):
        try:
            _loader.load(item)
            return
        except HTTPError as exc:
            if exc.code not in (404, 410):
                raise
    # Missing attachments may have alternatives. These still require review.
    _search.find(item, _loader)


@require_POST
@never_cache
def lookup(request, pk):
    item = get_object_or_404(Medication, pk=pk)
    photo = photo_for(item, photo_index())
    if photo or not can_lookup(item):
        return JsonResponse({"photo": photo})
    if not _busy.acquire(blocking=False):
        return JsonResponse({"photo": None}, status=202)
    try:
        # Another tab may have populated the cache since the first read.
        item.refresh_from_db()
        photo = photo_for(item, photo_index())
        if not photo and can_lookup(item):
            key = miss_key(item)
            try:
                find_photo(item)
            except READ_ERRORS:
                cache.set(key, True, 900)
            else:
                item.refresh_from_db()
                photo = photo_for(item, photo_index())
                if not photo:
                    cache.set(key, True, 86400)
        return JsonResponse({"photo": photo})
    finally:
        _busy.release()
