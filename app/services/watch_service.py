"""Overnight mode: drop a live recording in a folder, wake up to rendered clips.

A background thread looks at one folder every 30 seconds. A new video that
has stopped growing becomes a project; Find clips runs, the best clips are
chosen and rendered. A person still approves every clip in the morning, so
prices and claims are checked before anything is posted.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from app import config
from app.database import SessionLocal
from app.models import Clip, ClipStatus, Project
from app.services import file_service, platform_service, status_service, video_service

logger = logging.getLogger(__name__)

POLL_SECONDS = 30
SETTLE_SECONDS = 60  # a file must be untouched this long (OBS / downloads still writing)

_seen: dict[str, tuple[int, float]] = {}
_failed: set[str] = set()


def folder_status(settings: dict | None = None) -> dict:
    settings = settings or config.load_settings()
    folder = str(settings.get("overnight_folder") or "").strip()
    return {
        "enabled": bool(settings.get("overnight_enabled")) and bool(folder),
        "folder": folder,
        "exists": bool(folder) and Path(folder).is_dir(),
    }


def _known_paths(db) -> set[str]:
    rows = db.query(Project.source_video_path).filter(Project.source_video_path != "").all()
    out = set()
    for (path,) in rows:
        try:
            out.add(str(Path(path).resolve()).lower())
        except OSError:
            continue
    return out


def scan(settings: dict | None = None, *, settle_seconds: float = SETTLE_SECONDS, now: float | None = None) -> list[int]:
    """Look at the folder once. Returns the ids of projects started."""
    settings = settings or config.load_settings()
    state = folder_status(settings)
    if not state["enabled"] or not state["exists"]:
        return []
    now = now or time.time()
    started: list[int] = []
    db = SessionLocal()
    try:
        known = _known_paths(db)
        for path in sorted(Path(state["folder"]).iterdir()):
            if not path.is_file() or not file_service.has_allowed_extension(path.name):
                continue
            key = str(path.resolve()).lower()
            if key in known or key in _failed:
                continue
            stat = path.stat()
            sig = (stat.st_size, stat.st_mtime)
            previous = _seen.get(key)
            _seen[key] = sig
            if previous != sig or now - stat.st_mtime < settle_seconds or stat.st_size == 0:
                continue  # still being written, or first time seen
            try:
                started.append(_start_project(db, path.resolve(), settings))
            except Exception as exc:  # noqa: BLE001 - one bad file must not stop the watcher
                _failed.add(key)
                logger.warning("Overnight mode skipped %s: %s", path.name, exc)
    finally:
        db.close()
    return started


def _start_project(db, path: Path, settings: dict) -> int:
    from app.services import job_service, transcription_service

    info = video_service.probe(str(path))
    if not info.duration:
        raise video_service.VideoError("no video length")
    brand_id = settings.get("overnight_brand_id")
    project = Project(
        project_name=path.stem[:200],
        client_id=int(brand_id) if str(brand_id or "").isdigit() else None,
        language=str(settings.get("default_language") or "English"),
        platform=str(settings.get("overnight_platform") or "TikTok Live"),
        source_permission=True,  # confirmed once when overnight mode was switched on
        music_rights_confirmed=True,
        source_video_path=str(path),
        source_duration=round(info.duration, 3),
    )
    db.add(project)
    db.commit()
    db.refresh(project)
    status_service.sync_status(db, project)
    try:
        file_service.make_thumbnail(path, config.THUMBNAILS_DIR / f"project_{project.id}.jpg",
                                    seek=min(2.0, info.duration / 2))
    except Exception:  # noqa: BLE001
        pass
    if not transcription_service.available().get("available"):
        logger.warning("Overnight mode: speech-to-text is not installed; %s waits for a transcript.", path.name)
        return project.id
    job_service.enqueue(db, project.id, "transcribe", payload={
        "language": project.language, "then_analyze": True,
        "then_render": bool(settings.get("overnight_render", True)),
    })
    logger.info("Overnight mode: started project %s from %s", project.id, path.name)
    return project.id


def pick_and_render(db, project: Project) -> list[int]:
    """Choose the best clips (no look-alikes) and queue their renders."""
    from app.services import job_service

    target = config.clip_target(project.target_clip_count, project.source_duration)
    chosen = [c for c in project.clips if c.status in status_service.SELECTED_STATUSES]
    for clip in sorted((c for c in project.clips if c.status == ClipStatus.CANDIDATE), key=lambda c: -c.score):
        if len(chosen) >= target:
            break
        if any(platform_service.similar(clip, other) for other in chosen):
            continue
        clip.status = ClipStatus.SELECTED
        clip.sort_order = len(chosen)
        db.add(clip)
        chosen.append(clip)
    db.commit()
    status_service.sync_status(db, project)
    to_render = [c.id for c in chosen if c.status == ClipStatus.SELECTED and not c.output_path]
    job_service.enqueue_many(db, project.id, "render_clip", to_render)
    return to_render


class FolderWatcher(threading.Thread):
    def __init__(self, interval: float = POLL_SECONDS) -> None:
        super().__init__(name="overnight-watcher", daemon=True)
        self.interval = interval
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                scan()
            except Exception:  # noqa: BLE001
                logger.exception("Overnight folder check failed")

    def stop(self) -> None:
        self._stop.set()


__all__ = ["FolderWatcher", "scan", "pick_and_render", "folder_status", "Clip"]
