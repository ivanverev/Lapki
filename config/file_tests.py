"""Exercise SQLite file locking without touching the application database."""

from pathlib import Path
from tempfile import gettempdir
from uuid import uuid4

from .settings import *
from .settings import DATABASES

DATABASES = {
    "default": {
        **DATABASES["default"],
        "TEST": {"NAME": str(Path(gettempdir()) / f"lapki-test-{uuid4().hex}.sqlite3")},
    }
}
