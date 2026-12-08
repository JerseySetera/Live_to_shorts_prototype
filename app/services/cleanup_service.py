"""Storage cleanup: keep a seller's PC from filling up.

A three-hour live is 5-10 GB, and the app also keeps a review copy, renders
and delivery ZIPs. Without cleanup a PC that clips every day fills within
weeks. What goes, safest first:

1. Leftovers that nothing points at: recordings that were replaced, temp
   files, files of deleted projects.
2. The original recording and its review copy of a project that is
   Delivered or Archived and was last touched more than N days ago
   (Settings, default 14; 0 turns it off). Its clips, transcript, Mine Board
   and delivery ZIPs stay. A recording the seller linked from elsewhere on
   the PC is never deleted, only forgotten.
"""

from __future__ import annotations

import logging
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from app import config
from app.models import ProcessingJob, Project, ProjectStatus
from app.services import file_service

logger = logging.getLogger(__name__)

DEFAULT_DAYS = 14
LEFTOVER_HOURS = 24
LOW_DISK_BYTES = 20 * 1024**3  # warn under 20 GB free
FINISHED = {ProjectStatus.DELIVERED, ProjectStatus.ARCHIVED}
_PROJECT_ID = re.compile(r"^project_(\d+)")
_CLIP_ID = re.compile(r"^clip_(\d+)$")


@dataclass
class Result:
    freed: int = 0
    files: int = 0
    sources: list[str] = field(default_factory=list)  # project names whose recording went

    def add(self, path: Path) -> None:
        size = size_of(path)
        if file_service.delete_path(path):
            self.freed += size
            self.files += 1


def size_of(path: Path) -> int:
    try:
        if path.is_dir():
            return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
        return path.stat().st_size if path.exists() else 0
    except OSError:
        return 0


def human(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit in ("B", "KB") else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def retention_days() -> int:
    try:
        return max(0, int(config.load_settings().get("cleanup_after_days", DEFAULT_DAYS)))
    except (TypeError, ValueError):
        return DEFAULT_DAYS


def usage() -> dict:
    """Sizes for the Settings page."""
    parts = {
        "Recordings": config.UPLOADS_DIR,
        "Review copies": config.PROXIES_DIR,
        "Clips": config.CLIPS_DIR,
        "Delivery ZIPs": config.EXPORTS_DIR,
        "Temporary": config.TEMP_DIR,
    }
    rows = [(label, size_of(path)) for label, path in parts.items()]
    try:
        free = shutil.disk_usage(config.DATA_DIR).free
    except OSError:
        free = 0
    return {
        "rows": [(label, human(size)) for label, size in rows],
        "total": human(sum(size for _, size in rows)),
        "free": human(free),
        "low": 0 < free < LOW_DISK_BYTES,
        "days": retention_days(),
    }


def _old(path: Path, hours: float) -> bool:
    try:
        return time.time() - path.stat().st_mtime > hours * 3600
    except OSError:
        return False


def _is_stored(path: str) -> bool:
    try:
        Path(path).resolve().relative_to(config.UPLOADS_DIR.resolve())
        return True
    except (ValueError, OSError):
        return False


def _busy(db, project_id: int) -> bool:
    from app.models import JobStatus

    return db.query(ProcessingJob).filter(
        ProcessingJob.project_id == project_id,
        ProcessingJob.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
    ).first() is not None


def run(db, *, days: int | None = None, now: datetime | None = None) -> Result:
    days = retention_days() if days is None else days
    now = now or datetime.utcnow()
    result = Result()
    projects = {p.id: p for p in db.query(Project).all()}
    clip_ids = {cid for p in projects.values() for cid in (c.id for c in p.clips)}

    # 1a. recordings that were replaced or switched off, after a day's grace
    for f in config.UPLOADS_DIR.glob("project_*/*"):
        if f.is_file() and (".replaced_" in f.name or f.name.endswith(".disabled")) and _old(f, LEFTOVER_HOURS):
            result.add(f)

    # 1b. temp files (style previews prune themselves)
    if config.TEMP_DIR.exists():
        for f in config.TEMP_DIR.rglob("*"):
            if f.is_file() and _old(f, LEFTOVER_HOURS) and f.parent.name != "style_previews":
                result.add(f)

    # 1c. files of projects or clips that no longer exist
    for folder in (config.UPLOADS_DIR, config.PROXIES_DIR, config.THUMBNAILS_DIR, config.CHAT_DIR,
                   config.PRODUCTS_DIR, config.ANALYSIS_DIR, config.TRANSCRIPTS_DIR):
        if not folder.exists():
            continue
        for item in folder.iterdir():
            m = _PROJECT_ID.match(item.name)
            if m and int(m.group(1)) not in projects and _old(item, 1):
                result.add(item)
    if config.CLIPS_DIR.exists():
        for item in config.CLIPS_DIR.iterdir():
            m = _CLIP_ID.match(item.name)
            if m and int(m.group(1)) not in clip_ids and _old(item, 1):
                result.add(item)

    # 2. recordings of finished projects
    if days > 0:
        cutoff = now - timedelta(days=days)
        for project in projects.values():
            source = project.source_video_path
            if (not source or project.status not in FINISHED or project.updated_at > cutoff
                    or _busy(db, project.id)):
                continue
            if _is_stored(source):
                result.add(Path(source))
            proxy = file_service.proxy_path(project.id)
            if proxy.exists():
                result.add(proxy)
            file_service.drop_proxy(project.id)
            project.source_video_path = ""  # status stays Delivered/Archived (operator-owned)
            db.add(project)
            result.sources.append(project.project_name)
        db.commit()

    if result.files:
        logger.info("Storage cleanup: freed %s in %d item(s); recordings removed for %s",
                    human(result.freed), result.files, ", ".join(result.sources) or "none")
    return result
