"""HTTPS-only configuration for an explicitly selected deployment."""

import os

from django.core.exceptions import ImproperlyConfigured

from .settings import *
from .settings import ALLOWED_HOSTS, DEBUG

if DEBUG:
    raise ImproperlyConfigured("Для сервера задайте DJANGO_DEBUG=False.")
if not ALLOWED_HOSTS or any(
    host.startswith(".") or "*" in host or "/" in host or host in {"localhost", "127.0.0.1"}
    for host in ALLOWED_HOSTS
):
    raise ImproperlyConfigured("Укажите конкретные домены сервера в DJANGO_ALLOWED_HOSTS.")

if os.getenv("DJANGO_TRUST_HTTPS_PROXY", "").lower() in {"true", "1"}:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

SECURE_HSTS_INCLUDE_SUBDOMAINS = False
SECURE_HSTS_PRELOAD = False
