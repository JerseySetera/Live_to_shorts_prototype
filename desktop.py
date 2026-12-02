"""Live Clip Studio - desktop launcher (the program testers double-click).

* Opens the app in the default browser once the local server is ready.
* Picks a free port (8000 first) and remembers it, so starting the program a
  second time just reopens the browser instead of starting a second copy.
* Everything stays on this computer: the server only answers on 127.0.0.1.

Closing the console window stops the app.
"""

from __future__ import annotations

import multiprocessing
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

HOST = "127.0.0.1"
PREFERRED_PORT = 8000


def _port_file() -> Path:
    from app import config

    return config.DATA_DIR / "app.port"


def _ping(port: int, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port}/api/ping", timeout=timeout) as resp:
            return resp.status == 200 and b"Live Clip Studio" in resp.read()
    except Exception:  # noqa: BLE001 - not running / not ours
        return False


def _already_running() -> int | None:
    try:
        port = int(_port_file().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return port if _ping(port) else None


def _free_port() -> int:
    for port in [PREFERRED_PORT] + list(range(8001, 8050)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((HOST, port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def _open_when_ready(port: int) -> None:
    for _ in range(240):  # up to ~2 minutes on a slow first start
        if _ping(port, timeout=0.5):
            webbrowser.open(f"http://{HOST}:{port}/")
            return
        time.sleep(0.5)


def _banner(port: int) -> None:
    from app import config

    print()
    print(f"  {config.APP_NAME} {config.APP_VERSION}")
    print("  " + "-" * 56)
    print(f"  Running at   http://{HOST}:{port}/   (this computer only)")
    print(f"  Your files   {config.DATA_DIR}")
    print("  " + "-" * 56)
    print("  Keep this window open while you use the app.")
    print("  Close it to quit.")
    print()


def main() -> int:
    multiprocessing.freeze_support()
    os.environ.setdefault("LTS_HOST", HOST)

    from app import config

    config.create_directories()

    running = _already_running()
    if running:
        print(f"  {config.APP_NAME} is already running - opening it in your browser.")
        webbrowser.open(f"http://{HOST}:{running}/")
        time.sleep(1.5)
        return 0

    port = _free_port()
    os.environ["LTS_PORT"] = str(port)
    try:
        _port_file().write_text(str(port), encoding="utf-8")
    except OSError:
        pass

    _banner(port)
    if "--no-browser" not in sys.argv:
        threading.Thread(target=_open_when_ready, args=(port,), daemon=True).start()

    import uvicorn

    from app.main import app

    try:
        uvicorn.run(app, host=HOST, port=port, log_level="warning")
    except KeyboardInterrupt:
        pass
    finally:
        try:
            _port_file().unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
