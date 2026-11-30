"""Local background job runner.

Plain Python thread + SQLite. No Redis, no Celery, no cloud queues.
Jobs survive a restart (state is persisted in processing_jobs) and only one
job runs at a time so the UI stays responsive.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import traceback
from datetime import datetime
from typing import Callable

from sqlalchemy.orm import Session

from app import config
from app.database import SessionLocal
from app.models import (
    Clip,
    ClipStatus,
    JobStatus,
    JobType,
    ProcessingJob,
    Project,
    ProjectStatus,
    Transcript,
)
from app.services import (
    highlight_service,
    packaging_service,
    status_service,
    subtitle_service,
    transcription_service,
    video_service,
)

logger = logging.getLogger("lts.jobs")

MAX_ATTEMPTS = 3
# Safety net: a job that stops making progress (hung download, stuck FFmpeg,
# ...) must not block the single-worker queue forever. A RUNNING job older
# than this is failed so the rest of the queue can move; it stays retryable.
STALL_TIMEOUT_SECONDS = 60 * 60
_claim_lock = threading.Lock()

JobHandler = Callable[[ProcessingJob, Session, Callable[[float], None]], None]


def enqueue(
    db: Session,
    project_id: int,
    job_type: str,
    clip_id: int | None = None,
    payload: dict | None = None,
) -> ProcessingJob:
    """Queue a job. Duplicate PENDING/RUNNING jobs for the same target are re-used."""
    existing = (
        db.query(ProcessingJob)
        .filter(
            ProcessingJob.project_id == project_id,
            ProcessingJob.job_type == job_type,
            ProcessingJob.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            ProcessingJob.clip_id == clip_id if clip_id is not None else ProcessingJob.clip_id.is_(None),
        )
        .order_by(ProcessingJob.created_at.asc())
        .first()
    )
    if existing:
        return existing

    job = ProcessingJob(
        project_id=project_id,
        clip_id=clip_id,
        job_type=job_type,
        status=JobStatus.PENDING,
        progress=0.0,
        attempts=0,
        payload_json=json.dumps(payload or {}),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    logger.info("Queued job %s (%s) for project %s", job.id, job_type, project_id)
    return job


def enqueue_many(db: Session, project_id: int, job_type: str, clip_ids: list[int]) -> list[ProcessingJob]:
    return [enqueue(db, project_id, job_type, clip_id=cid) for cid in clip_ids]


def retry(db: Session, job: ProcessingJob) -> ProcessingJob:
    if job.status not in (JobStatus.FAILED,):
        return job
    job.status = JobStatus.PENDING
    job.progress = 0.0
    job.error_message = ""
    job.started_at = None
    job.completed_at = None
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def cancel(db: Session, job: ProcessingJob) -> ProcessingJob:
    if job.status == JobStatus.PENDING:
        job.status = JobStatus.CANCELLED
        job.completed_at = datetime.utcnow()
        db.add(job)
        db.commit()
    return job


def recover_interrupted(db: Session) -> int:
    """On startup: jobs left RUNNING by a crash/restart are re-queued (or failed)."""
    rows = db.query(ProcessingJob).filter(ProcessingJob.status == JobStatus.RUNNING).all()
    for job in rows:
        if job.attempts >= MAX_ATTEMPTS:
            job.status = JobStatus.FAILED
            job.error_message = "Interrupted by an application restart (attempt limit reached). Retry manually."
            job.completed_at = datetime.utcnow()
        else:
            job.status = JobStatus.PENDING
            job.error_message = "Interrupted by an application restart - requeued."
            job.started_at = None
        db.add(job)
    if rows:
        db.commit()
        logger.warning("Recovered %d interrupted job(s)", len(rows))
    return len(rows)


# --------------------------------------------------------------- handlers ----


def _save_transcript(db: Session, project: Project, text: str, segments: list[dict], srt_path, origin: str) -> Transcript:
    project.updated_at = datetime.utcnow()
    db.add(project)
    db.commit()
    return transcription_service.replace_transcript(
        db,
        project,
        text=text,
        segments=segments,
        srt_path=srt_path,
        origin=origin,
    )


def _handle_transcribe(job: ProcessingJob, db: Session, progress: Callable[[float], None]) -> None:
    project = db.get(Project, job.project_id)
    if project is None:
        raise RuntimeError("Project no longer exists.")
    if not project.source_video_path:
        raise RuntimeError("No recording uploaded yet.")
    if not config.ffmpeg_info()["available"]:
        raise RuntimeError("FFmpeg/FFprobe not found - see README for installation.")

    payload = json.loads(job.payload_json or "{}")
    text, segments, srt_path = transcription_service.transcribe(
        project.source_video_path,
        language=payload.get("language") or project.language,
        progress_cb=progress,
        project_id=project.id,
    )
    _save_transcript(db, project, text, segments, srt_path, origin="whisper")


def _handle_highlights(job: ProcessingJob, db: Session, progress: Callable[[float], None]) -> None:
    project = db.get(Project, job.project_id)
    if project is None:
        raise RuntimeError("Project no longer exists.")
    transcript = project.transcript
    if transcript is None:
        raise RuntimeError("Transcribe the recording first (or paste a transcript).")

    segments = subtitle_service.load_json_segments(transcript.segments_json)
    if not segments:
        raise RuntimeError("The stored transcript has no timestamped segments.")
    source_duration = project.source_duration or max(
        (float(s.get("end", 0)) for s in segments), default=0.0
    )

    suggestions = highlight_service.suggest(
        segments=segments,
        product_details=project.product_details,
        category=project.product_category,
        language=project.language,
        source_duration=source_duration,
        transcript_text=transcript.transcript_text,
        progress_cb=progress,
    )

    existing_starts = [c.start_time for c in project.clips]
    added = 0
    for order, item in enumerate(suggestions, start=1):
        if any(abs(item["start_time"] - s) < 0.5 for s in existing_starts):
            continue
        clip = Clip(
            project_id=project.id,
            start_time=item["start_time"],
            end_time=item["end_time"],
            category=item["category"],
            title=item["title"],
            hook=item["hook"],
            caption=item["caption"],
            cta=item["cta"],
            transcript_evidence=item["transcript_evidence"],
            explanation=item["explanation"],
            status=ClipStatus.CANDIDATE,
            origin="ollama",
            sort_order=order,
        )
        db.add(clip)
        added += 1
    db.commit()
    if added == 0:
        raise RuntimeError(
            "All suggestions from the local model overlapped existing candidates. "
            "Review the current candidates or add clips manually."
        )


def _handle_render_clip(job: ProcessingJob, db: Session, progress: Callable[[float], None]) -> None:
    clip = db.get(Clip, job.clip_id) if job.clip_id else None
    if clip is None:
        raise RuntimeError("Clip no longer exists.")
    project = db.get(Project, clip.project_id)
    if project is None or not project.source_video_path:
        raise RuntimeError("The source recording is missing - upload it again.")

    from app.services.video_service import validate_clip_range

    validate_clip_range(clip.start_time, clip.end_time, project.source_duration)

    settings = config.load_settings()
    clip_dir = video_service.clip_dir_for(clip.id)
    segments = []
    transcript = project.transcript
    if transcript is not None and clip.subtitle_enabled:
        all_segments = subtitle_service.load_json_segments(transcript.segments_json)
        segments = subtitle_service.clip_segments(all_segments, clip.start_time, clip.end_time)

    subtitle_service.write_clip_subtitles(clip_dir, segments, clip.duration)
    subtitle_service.write_hook_subtitle(clip_dir, clip.hook, clip.duration)

    out_w, out_h = config.output_size()
    output = clip_dir / "clip.mp4"
    video_service.render_clip(
        source=project.source_video_path,
        output=output,
        start=clip.start_time,
        end=clip.end_time,
        crop_position=clip.crop_position,
        srt_path=clip_dir / "clip.srt" if segments and clip.subtitle_enabled else None,
        hook_srt_path=clip_dir / "hook.srt" if clip.hook.strip() else None,
        width=out_w,
        height=out_h,
        fps=config.OUTPUT_FPS,
        preset=str(settings.get("video_preset", "veryfast")),
        crf=str(settings.get("video_crf", "20")),
        burn_subtitles=bool(settings.get("burn_subtitles", True)),
        add_hook=bool(settings.get("add_hook_overlay", True)),
        progress_cb=progress,
    )

    # re-generated footage always goes back to human review
    clip.output_path = str(output)
    clip.status = ClipStatus.RENDERED
    clip.last_error = ""
    clip.updated_at = datetime.utcnow()
    db.add(clip)
    db.commit()


def _handle_package(job: ProcessingJob, db: Session, progress: Callable[[float], None]) -> None:
    project = db.get(Project, job.project_id)
    if project is None:
        raise RuntimeError("Project no longer exists.")
    progress(0.2)
    delivery = packaging_service.build_package(project)
    progress(0.8)
    db.add(delivery)
    packaging_service.mark_delivered(project, delivery)
    db.add(project)
    db.commit()
    progress(1.0)


HANDLERS: dict[str, JobHandler] = {
    JobType.TRANSCRIBE: _handle_transcribe,
    JobType.HIGHLIGHTS: _handle_highlights,
    JobType.RENDER_CLIP: _handle_render_clip,
    JobType.PACKAGE: _handle_package,
}


def run_job(job_id: int) -> None:
    """Execute one job synchronously (used by the worker and by tests)."""
    db = SessionLocal()
    job = db.get(ProcessingJob, job_id)
    if job is None:
        db.close()
        return
    handler = HANDLERS.get(job.job_type)
    if handler is None:
        job.status = JobStatus.FAILED
        job.error_message = f"Unknown job type '{job.job_type}'."
        job.completed_at = datetime.utcnow()
        db.add(job)
        db.commit()
        db.close()
        return

    last_update = {"t": 0.0, "value": -1.0}

    def progress(value: float) -> None:
        now = time.time()
        value = max(0.0, min(1.0, float(value)))
        if value >= 1.0 or now - last_update["t"] >= 0.4 or value - last_update["value"] >= 0.05:
            last_update.update(t=now, value=value)
            job.progress = round(value, 3)
            db.add(job)
            db.commit()

    logger.info("Job %s started (%s)", job.id, job.job_type)
    try:
        handler(job, db, progress)
        job.status = JobStatus.COMPLETED
        job.progress = 1.0
        job.error_message = ""
        job.completed_at = datetime.utcnow()
        db.add(job)
        db.commit()
        logger.info("Job %s completed (%s)", job.id, job.job_type)
        _sync_project_status(db, job.project_id)
    except Exception as exc:  # noqa: BLE001 - job failures must be recorded, not swallowed
        db.rollback()
        message = str(exc).strip() or exc.__class__.__name__
        logger.error("Job %s failed: %s\n%s", job.id, message, traceback.format_exc(limit=4))
        job = db.get(ProcessingJob, job_id) or job
        job.status = JobStatus.FAILED
        job.error_message = message[:2000]
        job.completed_at = datetime.utcnow()
        db.add(job)

        # Keep the clip honest when a render job dies.
        if job.job_type == JobType.RENDER_CLIP and job.clip_id:
            clip = db.get(Clip, job.clip_id)
            if clip is not None:
                clip.status = ClipStatus.FAILED
                clip.last_error = message[:2000]
                clip.updated_at = datetime.utcnow()
                db.add(clip)
        db.commit()
        _sync_project_status(db, job.project_id)
    finally:
        db.close()


def _sync_project_status(db: Session, project_id: int | None) -> None:
    """Refresh the project stage as soon as a job lands.

    Without this the stored status only changes on the next page load, so the
    dashboard/analytics API would lag behind reality (e.g. still RENDERING
    while every draft is already RENDERED).
    """
    if not project_id:
        return
    project = db.get(Project, project_id)
    if project is None:
        return
    try:
        status_service.sync_status(db, project)
    except Exception:  # noqa: BLE001 - never fail a finished job over bookkeeping
        logger.warning("Could not refresh status of project %s", project_id, exc_info=True)


def _fail_if_stalled(db: Session, job: ProcessingJob, now: datetime) -> bool:
    """Fail a RUNNING job that has been running past STALL_TIMEOUT_SECONDS.

    Returns True when the job was failed, so the caller can fall through and
    claim the next pending job instead of waiting forever.
    """
    if job.started_at is None:
        return False
    elapsed = (now - job.started_at).total_seconds()
    if elapsed < STALL_TIMEOUT_SECONDS:
        return False
    minutes = int(elapsed // 60)
    message = (
        f"Stopped after {minutes} minutes without finishing - the job looks stuck. "
        "Retry it, or use the manual transcript fallback."
    )
    job.status = JobStatus.FAILED
    job.error_message = message
    job.completed_at = now
    db.add(job)
    # Keep the clip honest when a render job wedges.
    if job.job_type == JobType.RENDER_CLIP and job.clip_id:
        clip = db.get(Clip, job.clip_id)
        if clip is not None:
            clip.status = ClipStatus.FAILED
            clip.last_error = message
            clip.updated_at = now
            db.add(clip)
    db.commit()
    logger.error(
        "Job %s stalled for %d minutes - marked failed so the queue can continue",
        job.id,
        minutes,
    )
    return True


def claim_next_job() -> int | None:
    """Atomically move the oldest PENDING job to RUNNING.

    Only one job may be RUNNING at a time so local rendering never fights for
    the CPU and the UI stays responsive.
    """
    with _claim_lock:
        db = SessionLocal()
        try:
            running = (
                db.query(ProcessingJob)
                .filter(ProcessingJob.status == JobStatus.RUNNING)
                .first()
            )
            if running is not None and not _fail_if_stalled(db, running, datetime.utcnow()):
                return None
            job = (
                db.query(ProcessingJob)
                .filter(ProcessingJob.status == JobStatus.PENDING)
                .order_by(ProcessingJob.created_at.asc(), ProcessingJob.id.asc())
                .first()
            )
            if job is None:
                return None
            if job.attempts >= MAX_ATTEMPTS:
                job.status = JobStatus.FAILED
                job.error_message = job.error_message or "Attempt limit reached."
                job.completed_at = datetime.utcnow()
                db.add(job)
                db.commit()
                return None
            job.status = JobStatus.RUNNING
            job.attempts = (job.attempts or 0) + 1
            job.progress = 0.0
            job.started_at = datetime.utcnow()
            job.error_message = ""
            db.add(job)
            db.commit()
            return job.id
        finally:
            db.close()


class JobWorker(threading.Thread):
    """Single background thread that drains the job table one job at a time."""

    def __init__(self, poll_interval: float = 1.0):
        super().__init__(name="lts-job-worker", daemon=True)
        self.poll_interval = poll_interval
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        logger.info("Job worker started (one job at a time, polling every %.1fs)", self.poll_interval)
        while not self._stop_event.is_set():
            try:
                job_id = claim_next_job()
            except Exception:  # pragma: no cover - defensive
                logger.exception("Failed to claim a job")
                job_id = None
            if job_id is None:
                self._stop_event.wait(self.poll_interval)
                continue
            try:
                run_job(job_id)
            except Exception:  # pragma: no cover - defensive
                logger.exception("Unhandled error while running job %s", job_id)
        logger.info("Job worker stopped")


# -------------------------------------------------------------- convenience --


def project_jobs(db: Session, project_id: int, limit: int = 30) -> list[ProcessingJob]:
    return (
        db.query(ProcessingJob)
        .filter(ProcessingJob.project_id == project_id)
        .order_by(ProcessingJob.created_at.desc())
        .limit(limit)
        .all()
    )


def has_active_jobs(db: Session, project_id: int) -> bool:
    return (
        db.query(ProcessingJob.id)
        .filter(
            ProcessingJob.project_id == project_id,
            ProcessingJob.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
        )
        .first()
        is not None
    )
