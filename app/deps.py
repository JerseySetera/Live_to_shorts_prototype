"""Shared FastAPI dependencies, Jinja environment and small template helpers."""

from __future__ import annotations

import html
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.services import journey_service
from app import config
from app.database import get_db
from app.models import Project

templates = Jinja2Templates(directory=str(config.TEMPLATES_DIR))


# ------------------------------------------------------------- filters -------


def fmt_duration(seconds: float | None) -> str:
    """125.4 -> '02:05', 3725 -> '01:02:05'."""
    if seconds is None:
        return "-"
    total = int(round(float(seconds)))
    h, rem = divmod(max(0, total), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_timestamp(seconds: float | None) -> str:
    """Seconds -> 'HH:MM:SS.mmm' (clip editor timestamp fields)."""
    if seconds is None:
        return "00:00:00.000"
    ms = int(round(max(0.0, float(seconds)) * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def parse_timestamp(value: str | float | int | None) -> float:
    """'01:02:03.500' | '62.5' | '1:02' -> seconds. Raises ValueError."""
    if value is None:
        raise ValueError("Empty timestamp")
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        raise ValueError("Empty timestamp")
    parts = text.split(":")
    if len(parts) > 3:
        raise ValueError(f"Invalid timestamp: {value!r}")
    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise ValueError(f"Invalid timestamp: {value!r}") from exc
    seconds = 0.0
    for part in nums:
        if part < 0:
            raise ValueError(f"Timestamp cannot be negative: {value!r}")
        seconds = seconds * 60 + part
    return seconds


def fmt_money(value: float | None) -> str:
    try:
        return f"PHP {float(value or 0):,.2f}"
    except (TypeError, ValueError):
        return "PHP 0.00"


def fmt_bytes(value: float | None) -> str:
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{size:.0f} B"
        size /= 1024
    return f"{size:.1f} TB"


def fmt_date(value: datetime | None, with_time: bool = False) -> str:
    if not value:
        return "-"
    return value.strftime("%Y-%m-%d %H:%M") if with_time else value.strftime("%Y-%m-%d")


def status_class(status: str) -> str:
    return "st-" + str(status or "").lower()


def media_url(path: str) -> str:
    """Turn an absolute local file path into a /media/ URL (local only).

    Returns an empty string for files outside data/ - those are not served.
    """
    if not path:
        return ""
    from pathlib import Path as _Path

    try:
        rel = _Path(str(path)).resolve().relative_to(config.DATA_DIR.resolve())
    except (ValueError, OSError):
        return ""
    return "/media/" + quote(rel.as_posix())


def review_video_url(project) -> str:
    """Best URL for watching the recording in the browser.

    Prefers the small H.264 review proxy written during analysis (a 4K/HEVC
    original is heavy for a laptop browser and Firefox cannot play HEVC at
    all), then the original through /projects/{id}/source-video, which also
    works for recordings linked from outside the data folder.
    """
    if project is None or not getattr(project, "source_video_path", ""):
        return ""
    from app.services import file_service

    if file_service.proxy_is_current(project.id, project.source_video_path):
        return media_url(str(file_service.proxy_path(project.id)))
    return f"/projects/{project.id}/source-video"


templates.env.filters.update(
    {
        "fmt_duration": fmt_duration,
        "fmt_timestamp": fmt_timestamp,
        "mmss": lambda t: f"{int(t or 0) // 60}:{int(t or 0) % 60:02d}",
        "fmt_money": fmt_money,
        "fmt_bytes": fmt_bytes,
        "fmt_date": fmt_date,
        "status_class": status_class,
        "project_label": journey_service.project_label,
        "clip_label": journey_service.clip_label,
        "media_url": media_url,
        "e": lambda v: html.escape(str(v if v is not None else "")),
    }
)
# usable both as {{ media_url(path) }} and {{ path | media_url }}
def _static_version() -> str:
    """Cache-buster for /static links: changes whenever CSS/JS is edited, so
    a tester who updates the app never runs yesterday's cached script."""
    newest = 0.0
    for name in ("css/styles.css", "js/app.js", "js/htmx.min.js"):
        try:
            newest = max(newest, (config.STATIC_DIR / name).stat().st_mtime)
        except OSError:
            continue
    return f"{config.APP_VERSION}-{int(newest)}"


templates.env.globals.update(
    {
        "media_url": media_url,
        "fmt_duration": fmt_duration,
        "review_video_url": review_video_url,
        "static_version": _static_version(),
    }
)


# ------------------------------------------------------------ redirects ------


def redirect_with(url: str, msg: str = "", err: str = "", anchor: str = "") -> RedirectResponse:
    """Redirect carrying a flash message in the query string (stateless)."""
    from urllib.parse import urlencode

    params = {}
    if msg:
        params["msg"] = msg
    if err:
        params["err"] = err
    if params:
        url = f"{url}?{urlencode(params)}"
    if anchor:
        url = f"{url}#{anchor}"
    return RedirectResponse(url=url, status_code=303)


def sidebar_projects(limit: int = 5) -> list[dict]:
    """Most recently updated projects, for the sidebar quick-jump links.

    Runs on every page render, so it must never take a page down: any database
    problem simply yields no quick links.
    """
    try:
        from app.database import SessionLocal

        db = SessionLocal()
        try:
            rows = (
                db.query(Project.id, Project.project_name, Project.status)
                .order_by(Project.updated_at.desc())
                .limit(limit)
                .all()
            )
        finally:
            db.close()
        return [{"id": r[0], "name": r[1], "status": r[2]} for r in rows]
    except Exception:  # noqa: BLE001 - a navigation aid, never critical
        return []


def render(request: Request, template: str, context: dict | None = None, status: int = 200):
    """Render a page with the standard navigation context."""
    ctx = {
        "request": request,
        "app_name": config.APP_NAME,
        "app_version": config.APP_VERSION,
        "nav": request.url.path if request else "/",
        "msg": request.query_params.get("msg", "") if request else "",
        "err": request.query_params.get("err", "") if request else "",
        "ffmpeg": config.ffmpeg_info(),
        "whisper": config.whisper_available(),
        "ollama": config.ollama_check(),
        "settings": config.load_settings(),
        "sidebar_projects": sidebar_projects(),
    }
    if context:
        ctx.update(context)
    return templates.TemplateResponse(request, template, ctx, status_code=status)


def get_project_or_404(db: Session, project_id: int) -> Project:
    from fastapi import HTTPException

    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


__all__ = [
    "templates",
    "render",
    "redirect_with",
    "get_project_or_404",
    "fmt_duration",
    "fmt_timestamp",
    "parse_timestamp",
    "fmt_money",
    "fmt_bytes",
    "fmt_date",
    "status_class",
    "media_url",
    "get_db",
]
