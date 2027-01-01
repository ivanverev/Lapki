"""One local entry point for the existing installation or an isolated demo."""

import argparse
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.client import HTTPConnection, HTTPException
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".venv"
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def dependencies_ready():
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        name, pinned = line.split("==")
        try:
            if version(name) != pinned:
                return False
        except PackageNotFoundError:
            return False
    return True


def has_personal_database():
    # A management check can leave a zero-byte SQLite file behind.
    path = ROOT / "db.sqlite3"
    return path.is_file() and path.stat().st_size > 0


def running_here(port, demo):
    conn = HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        from config.instance import proof

        nonce = secrets.token_hex(16)
        conn.request("GET", "/login/", headers={"X-Lapki-Probe": nonce})
        response = conn.getresponse()
        response.read(65536)
        return response.status == 200 and secrets.compare_digest(
            response.getheader("X-Lapki-Instance", ""), proof(nonce, demo, ROOT)
        )
    except (OSError, HTTPException):
        return False
    finally:
        conn.close()


def open_when_ready(port, demo):
    for _ in range(100):
        if running_here(port, demo):
            webbrowser.open(f"http://127.0.0.1:{port}/")
            return
        time.sleep(0.25)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--demo", action="store_true", help="Use the separate demo database")
    mode.add_argument("--personal", action="store_true", help="Use or create the personal database")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    os.chdir(ROOT)
    if sys.version_info < (3, 12):  # noqa: UP036 - bootstrap can run under older Python
        parser.error("Use Python 3.12 or newer.")
    if Path(sys.prefix).resolve() != ENV.resolve():
        if not PYTHON.is_file():
            subprocess.run([sys.executable, "-m", "venv", str(ENV)], check=True)
        return subprocess.call([str(PYTHON), __file__, *sys.argv[1:]])

    if not dependencies_ready():
        try:
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "-r", "requirements.txt"], check=True
            )
        except subprocess.CalledProcessError:
            parser.error(
                "Не удалось установить зависимости. Проверьте доступ к пакетам pip "
                "и версию Python, затем повторите запуск."
            )
    if not Path(".env").exists():
        subprocess.run([sys.executable, "init_local.py"], check=True)

    demo = args.demo or (not args.personal and not has_personal_database())
    port = args.port if args.port is not None else (8001 if args.demo else 8000)
    if not 1 <= port <= 65535:
        parser.error("Port must be between 1 and 65535.")
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.demo" if demo else "config.settings"
    import django
    from django.conf import settings
    from django.core.management import call_command

    django.setup()
    if not settings.DEBUG:
        parser.error("Local launch requires DJANGO_DEBUG=True.")
    if running_here(port, demo):
        print(f"Лапки уже запущены · http://127.0.0.1:{port}/")
        if not args.no_browser:
            webbrowser.open(f"http://127.0.0.1:{port}/")
        return 0
    try:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))
    except OSError:
        parser.error(f"Порт {port} занят или недоступен. Укажите другой порт через --port.")
    call_command("migrate", interactive=False, verbosity=0)
    if demo:
        call_command("seed_demo", verbosity=0)
    print(f"Лапки · http://127.0.0.1:{port}/ · Ctrl+C для остановки", flush=True)
    if not args.no_browser:
        threading.Thread(target=open_when_ready, args=(port, demo), daemon=True).start()
    call_command("runserver", f"127.0.0.1:{port}", use_reloader=False)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
