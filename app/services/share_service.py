"""Send to phone: a short-lived, read-only download link on the home Wi-Fi.

The main app only listens on 127.0.0.1. Pressing "Send to phone" starts a
second tiny server on the local network that serves *only* the approved clips
of one project, behind a random token, and stops by itself after 30 minutes.
"""

from __future__ import annotations

import html
import logging
import mimetypes
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from app import config

logger = logging.getLogger(__name__)

PORTS = range(8765, 8776)
LIFETIME_SECONDS = 30 * 60
CHUNK = 1024 * 1024


@dataclass
class ShareFile:
    name: str
    path: Path
    title: str
    text: str


@dataclass
class Share:
    project_id: int
    token: str
    host: str
    port: int
    files: list[ShareFile]
    expires_at: float
    server: ThreadingHTTPServer | None = field(default=None, repr=False)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/s/{self.token}/"

    @property
    def minutes_left(self) -> int:
        return max(0, int((self.expires_at - time.time()) // 60))


_lock = threading.Lock()
_current: Share | None = None


def lan_ip() -> str:
    """This computer's address on the Wi-Fi (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))
            ip = probe.getsockname()[0]
            if not ip.startswith("127."):
                return ip
    except OSError:
        pass
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "127.0.0.1"


def _page(share: Share) -> bytes:
    items = "".join(
        f'<li><a class="dl" href="{i}.mp4" download="{html.escape(f.name)}">{html.escape(f.title)}</a>'
        f'<details><summary>Post text</summary><pre>{html.escape(f.text)}</pre></details></li>'
        for i, f in enumerate(share.files, start=1)
    )
    body = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Clips · {config.APP_NAME}</title>
<style>body{{font:16px/1.45 system-ui,sans-serif;background:#17151C;color:#F4F1EA;margin:0;padding:18px}}
h1{{font-size:1.3rem;margin:0 0 4px}}p{{color:#B9B4C4;margin:0 0 16px}}ul{{list-style:none;padding:0;margin:0}}
li{{background:#221F29;border-radius:12px;padding:14px;margin:0 0 10px}}
a.dl{{display:block;color:#17151C;background:#FFD23F;border-radius:10px;padding:12px 14px;font-weight:600;
text-decoration:none}}summary{{color:#B9B4C4;margin-top:8px}}pre{{white-space:pre-wrap;font:inherit;font-size:.9rem}}
</style></head><body><h1>{len(share.files)} clip{'s' if len(share.files) != 1 else ''} ready</h1>
<p>Tap a clip to save it to your phone, then post it from the app. This link stops working in
{share.minutes_left} minutes.</p><ul>{items}</ul></body></html>"""
    return body.encode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    server_version = "LiveClipStudioShare"
    sys_version = ""

    def log_message(self, fmt, *args):  # keep the console quiet
        logger.debug("share: " + fmt, *args)

    def _share(self) -> Share | None:
        share = getattr(self.server, "share", None)
        if share is None or time.time() > share.expires_at:
            return None
        return share

    def _not_found(self) -> None:
        self.send_response(404)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"This link has expired or does not exist.")

    def do_GET(self):  # noqa: N802
        share = self._share()
        match = re.fullmatch(r"/s/([A-Za-z0-9_-]+)/(?:(\d+)\.mp4)?", self.path.split("?")[0])
        if share is None or match is None or not secrets.compare_digest(match.group(1), share.token):
            return self._not_found()
        if match.group(2) is None:
            body = _page(share)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        index = int(match.group(2)) - 1
        if not 0 <= index < len(share.files) or not share.files[index].path.is_file():
            return self._not_found()
        self._send_file(share.files[index])

    def _send_file(self, item: ShareFile) -> None:
        size = item.path.stat().st_size
        start, end = 0, size - 1
        ranged = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
        if ranged and (ranged.group(1) or ranged.group(2)):
            if ranged.group(1):
                start = int(ranged.group(1))
                end = min(size - 1, int(ranged.group(2))) if ranged.group(2) else size - 1
            else:
                start = max(0, size - int(ranged.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(item.name)[0] or "video/mp4")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Disposition", f'attachment; filename="{item.name}"')
        self.end_headers()
        remaining = end - start + 1
        try:
            with item.path.open("rb") as handle:
                handle.seek(start)
                while remaining > 0:
                    block = handle.read(min(CHUNK, remaining))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)
        except (ConnectionError, OSError):
            pass  # the phone cancelled the download

    def do_HEAD(self):  # noqa: N802
        self._not_found()


def _bind(host: str) -> ThreadingHTTPServer:
    last: OSError | None = None
    for port in PORTS:
        try:
            server = ThreadingHTTPServer((host, port), _Handler)
            server.daemon_threads = True
            return server
        except OSError as exc:
            last = exc
    raise OSError(f"No free port between {PORTS.start} and {PORTS.stop - 1}: {last}")


def start(project_id: int, files: list[ShareFile], *, bind_host: str = "0.0.0.0",
          lifetime: float = LIFETIME_SECONDS) -> Share:
    """Start (or replace) the phone link for one project's clips."""
    global _current
    stop()
    server = _bind(bind_host)
    share = Share(project_id=project_id, token=secrets.token_urlsafe(12), host=lan_ip(),
                  port=server.server_address[1], files=files, expires_at=time.time() + lifetime, server=server)
    server.share = share  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, name="phone-share",
                     daemon=True).start()
    timer = threading.Timer(lifetime + 1, lambda: stop(share.token))
    timer.daemon = True
    timer.start()
    with _lock:
        _current = share
    logger.info("Phone link on port %s for project %s (%d clips)", share.port, project_id, len(files))
    return share


def current(project_id: int | None = None) -> Share | None:
    with _lock:
        share = _current
    if share is None or time.time() > share.expires_at:
        return None
    if project_id is not None and share.project_id != project_id:
        return None
    return share


def stop(token: str | None = None) -> None:
    """Stop the phone link (only that one when a token is given)."""
    global _current
    with _lock:
        share = _current
        if share is None or (token and share.token != token):
            return
        _current = None
    if share.server is not None:
        share.server.shutdown()
        share.server.server_close()
