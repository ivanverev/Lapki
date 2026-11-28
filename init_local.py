"""Create local settings once, preserving any existing configuration."""

import secrets
from pathlib import Path

path = Path(__file__).with_name(".env")
if path.exists():
    print(".env already exists. Existing settings were preserved.")
else:
    example = path.with_name(".env.example").read_text(encoding="utf-8")
    with path.open("x", encoding="utf-8") as target:
        target.write(
            example.replace("DJANGO_SECRET_KEY=", "DJANGO_SECRET_KEY=" + secrets.token_urlsafe(54))
        )
    print("Created local .env")
