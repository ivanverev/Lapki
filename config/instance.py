"""Local launcher identity. The HTTP response contains only a nonce-bound proof."""

import re
from pathlib import Path

from django.conf import settings
from django.utils.crypto import salted_hmac


def proof(nonce, demo, root):
    database = Path(settings.DATABASES["default"]["NAME"]).resolve()
    identity = (str(root.resolve()), str(database), bool(demo), nonce)
    return salted_hmac("lapki.local-launch", repr(identity), algorithm="sha256").hexdigest()


def local_instance(get_response):
    def middleware(request):
        response = get_response(request)
        nonce = request.headers.get("X-Lapki-Probe", "")
        if (
            settings.DEBUG
            and request.path == "/login/"
            and request.META.get("REMOTE_ADDR") == "127.0.0.1"
            and re.fullmatch("[a-f0-9]{32}", nonce)
        ):
            response["X-Lapki-Instance"] = proof(
                nonce, getattr(settings, "LOCAL_DEMO", False), settings.BASE_DIR
            )
        return response

    return middleware
