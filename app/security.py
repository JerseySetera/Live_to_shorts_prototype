"""Keep other websites out of the local app.

The app listens on 127.0.0.1, but any web page the seller opens can still
point their browser at it. Three checks close that door:

* Host: only local names are answered, so a DNS-rebinding page (a hostile
  domain that re-points itself to 127.0.0.1) cannot read our pages, such as
  the Mine Board's buyer names.
* Origin / Referer on form posts and other writes: a foreign page cannot
  submit our forms (delete a project, change settings).
* Sec-Fetch-Site: a foreign page cannot embed or fetch our videos, images or
  pages. Following a plain link to the app still works.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from starlette.responses import PlainTextResponse

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "testserver"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def allowed_hosts() -> set[str]:
    """Local names plus any the seller deliberately bound to (LTS_HOST) or
    listed in LTS_ALLOWED_HOSTS (comma-separated)."""
    hosts = set(LOCAL_HOSTS)
    bound = os.getenv("LTS_HOST", "").strip().lower()
    if bound and bound not in ("0.0.0.0", "::"):
        hosts.add(bound)
    for extra in os.getenv("LTS_ALLOWED_HOSTS", "").split(","):
        if extra.strip():
            hosts.add(extra.strip().lower())
    return hosts


def host_name(value: str) -> str:
    """'127.0.0.1:8000' -> '127.0.0.1', '[::1]:8000' -> '::1'."""
    value = (value or "").strip().lower()
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    if value.count(":") > 1:  # bare IPv6
        return value
    return value.split(":", 1)[0]


def check(method: str, path: str, headers) -> str | None:
    """Why this request must be refused, or None when it is fine."""
    hosts = allowed_hosts()
    if host_name(headers.get("host", "")) not in hosts:
        return "Unknown host"

    site = (headers.get("sec-fetch-site") or "").lower()
    if site == "cross-site" or site == "same-site":
        # A link from elsewhere that simply opens a page is harmless; anything
        # else (embedding, fetch, form posts) from another site is not.
        top_level_open = (
            method in ("GET", "HEAD")
            and (headers.get("sec-fetch-mode") or "").lower() == "navigate"
            and (headers.get("sec-fetch-dest") or "document").lower() == "document"
            and not path.startswith("/media/")
        )
        if not top_level_open:
            return "Cross-site request"

    if method not in SAFE_METHODS:
        # The form must come from this very app: same host AND port, so another
        # local web app (say on localhost:3000) cannot post to us either.
        here = (headers.get("host") or "").strip().lower()
        source = headers.get("origin")
        if source is None:
            source = headers.get("referer")
            if not source:
                return None  # not a browser form (scripts, tests)
        if _netloc(source) != here:
            return "Cross-site form"
    return None


def _netloc(url: str) -> str | None:
    if not url or url == "null":
        return None
    try:
        return urlsplit(url).netloc.lower() or None
    except ValueError:
        return None


async def middleware(request, call_next):
    reason = check(request.method.upper(), request.url.path, request.headers)
    if reason:
        return PlainTextResponse(
            f"Blocked: {reason}. Live Clip Studio only answers this computer's browser.",
            status_code=403,
        )
    response = await call_next(request)
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response
