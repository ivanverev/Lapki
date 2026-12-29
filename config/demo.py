"""Local demo only. Never load a personal database or production bot settings."""

from .settings import *
from .settings import BASE_DIR, DATABASES

LOCAL_DEMO = True
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
DATABASES = {"default": {**DATABASES["default"], "NAME": BASE_DIR / "demo.sqlite3"}}
MEDIA_ROOT = BASE_DIR / "media" / "demo"
SESSION_COOKIE_NAME = "lapki_demo_session"
CSRF_COOKIE_NAME = "lapki_demo_csrf"
TELEGRAM_BOT_TOKEN = TELEGRAM_BOT_USERNAME = LAPKI_SITE_URL = ""
TELEGRAM_WEBHOOK_SECRET = TELEGRAM_DISPATCH_SECRET = ""
