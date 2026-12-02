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
from pathlib import Path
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
    Product,
    Project,
    ProjectStatus,
    Transcript,
)
from app.services import (
    analysis_service,
    ass_service,
    brand_service,
    packaging_service,
    pause_service,
    status_service,
    subtitle_service,
    transcription_service,
    video_service,
)

logger = logging.getLogger("lts.jobs")

# Re-exported for callers that used to import the old delivery constant here.
MIN_DELIVERY_CLIPS = config.MIN_DELIVERY_CLIPS

MAX_ATTEMPTS = 3
# Safety net: a job that stops making progress (hung download, stuck FFmpeg,
# ...) must not block the single-worker queue forever. The clock is the last
# progress heartbeat, not the start time: a four-hour livestream can take well
# over an hour to transcribe on a laptop CPU and is perfectly healthy as long
# as it keeps reporting progress.
STALL_TIMEOUT_SECONDS = 30 * 60
_claim_lock = threading.Lock()

# job_id -> reason ("user" | "stalled") for RUNNING jobs that must stop.
_cancel_requests: dict[int, str] = {}
_cancel_lock = threading.Lock()


class JobCancelled(BaseException):
    """Raised inside a running job when the operator stops it.

    A BaseException on purpose: the services catch ``Exception`` to degrade
    gracefully (e.g. analysis continues without audio signals), and a stop
    request must not be swallowed as "signals unavailable".
    """


def request_cancel(job_id: int, reason: str = "user") -> None:
    with _cancel_lock:
        _cancel_requests[job_id] = reason
    _kill_ffmpeg_children()


def _cancel_reason(job_id: int) -> str | None:
    with _cancel_lock:
        return _cancel_requests.get(job_id)


def _clear_cancel(job_id: int) -> None:
    with _cancel_lock:
        _cancel_requests.pop(job_id, None)


def _kill_ffmpeg_children() -> int:
    """Stop FFmpeg/FFprobe started by this app (only one job runs at a time).

    Ending the child process makes the job's read loop hit end-of-stream at
    once, so a stop request is honoured even while FFmpeg is mid-file.
    """
    try:
        import os

        import psutil
    except Exception:  # noqa: BLE001 - psutil optional: progress check still stops it
        return 0
    killed = 0
    try:
        for child in psutil.Process(os.getpid()).children(recursive=True):
            try:
                if child.name().lower().startswith(("ffmpeg", "ffprobe")):
                    child.kill()
                    killed += 1
            except psutil.Error:
                continue
    except psutil.Error:
        return killed
    return killed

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
    """Cancel a queued job, or ask a running one to stop.

    A running job stops at its next progress tick (Whisper, analysis) or as
    soon as its FFmpeg process is ended (renders); the worker then records it
    as CANCELLED and moves on to the next job.
    """
    if job.status == JobStatus.PENDING:
        job.status = JobStatus.CANCELLED
        job.completed_at = datetime.utcnow()
        db.add(job)
        db.commit()
    elif job.status == JobStatus.RUNNING:
        request_cancel(job.id, "user")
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
        duration=float(project.source_duration or 0.0),
        # product and brand names help it hear "Lacoste", not "Locos"
        hotwords=brand_service.hotwords(project),
    )
    _save_transcript(db, project, text, segments, srt_path, origin="whisper")


def _handle_analyze(job: ProcessingJob, db: Session, progress: Callable[[float], None]) -> None:
    """Live-selling auto-clipper: transcript + room + chat + catalog -> clips."""
    project = db.get(Project, job.project_id)
    if project is None:
        raise RuntimeError("Project no longer exists.")
    payload = json.loads(job.payload_json or "{}")
    analysis_service.analyze_project(db, project, progress_cb=progress, payload=payload)


def _handle_highlights(job: ProcessingJob, db: Session, progress: Callable[[float], None]) -> None:
    """Old 'highlights' jobs now use the deterministic live-selling analysis.

    Ollama is only an optional copy polish inside that pass; it is no longer a
    hard requirement, so the pipeline keeps working fully offline.
    """
    _handle_analyze(job, db, progress)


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
    transcript = project.transcript
    spoken: list[dict] = []
    if transcript is not None:
        all_segments = subtitle_service.load_json_segments(transcript.segments_json)
        spoken = subtitle_service.clip_segments(all_segments, clip.start_time, clip.end_time)

    # --- pause removal: decide which parts of the clip to keep -------------
    keep = None
    mode = str(settings.get("pause_removal", "gentle") or "off").lower()
    if mode != "off" and clip.remove_pauses and spoken:
        profile = pause_service._rms_profile(project.source_video_path, clip.start_time, clip.duration)
        keep = pause_service.plan_keep(spoken, clip.duration, mode=mode, audio_profile=profile)
    out_duration = pause_service.kept_duration(keep, clip.duration)
    # captions move onto the shortened timeline
    segments = pause_service.remap_segments(spoken, keep) if clip.subtitle_enabled else []
    # correct product names in the burned-in captions
    segments = brand_service.fix_segments(segments, project)
    brand = brand_service.brand_for(project)

    # SRT is written for the delivery package, even when ASS does the burn-in.
    subtitle_service.write_clip_subtitles(clip_dir, segments, out_duration)
    subtitle_service.write_hook_subtitle(clip_dir, clip.hook, out_duration)

    out_w, out_h = config.output_size()

    layout = str(clip.layout or settings.get("default_layout") or "crop").lower()
    if layout not in config.CLIP_LAYOUTS:
        layout = "crop"

    # A split layout needs a product card; without one, keep the full frame.
    product_image: Path | None = None
    product = db.get(Product, clip.product_id) if clip.product_id else None
    if product is not None and getattr(product, "image_path", ""):
        source_image = Path(product.image_path)
        if source_image.exists():
            suffix = source_image.suffix.lower() or ".png"
            product_image = clip_dir / f"product{suffix}"
            try:
                product_image.write_bytes(source_image.read_bytes())
            except OSError:
                product_image = None
    if layout == "split" and product_image is None:
        layout = "blur_pad"

    burn = bool(settings.get("burn_subtitles", True))
    add_hook = bool(settings.get("add_hook_overlay", True))
    width = out_w
    height = out_h
    ass_path = None
    # Price Sync: the product list's current price wins over the spoken one.
    price_now = brand_service.current_price(clip, product)
    teaser = brand.teaser if clip.subtitle_enabled else ""
    watermark = brand.handle or str(settings.get("watermark_text", "") or "")
    if burn or add_hook or price_now or clip.offer_text or clip.cta or watermark or teaser:
        show_captions = segments if burn else []
        show_hook = clip.hook if add_hook else ""
        badge = ""
        if settings.get("price_badge_enabled", True):
            badge = price_now or clip.badge_text
        offer = clip.offer_text if settings.get("price_badge_enabled", True) else ""
        cta = clip.cta if settings.get("cta_banner_enabled", True) else ""
        ass_path = ass_service.write_clip_ass(
            clip_dir,
            show_captions,
            out_duration,
            hook=show_hook,
            price_badge=badge,
            offer_text=offer,
            cta=cta,
            watermark=watermark,
            style=ass_service.resolve_preset(
                clip.caption_preset or brand.caption_preset or settings.get("caption_style")
            ),
            width=width,
            height=height,
            teaser=teaser,
            accent=brand.accent,
        )
    logo = None
    if brand.logo_path and Path(brand.logo_path).exists():
        logo = clip_dir / ("logo" + Path(brand.logo_path).suffix.lower())
        try:
            logo.write_bytes(Path(brand.logo_path).read_bytes())
        except OSError:
            logo = None

    output = clip_dir / "clip.mp4"
    video_service.render_clip(
        source=project.source_video_path,
        output=output,
        start=clip.start_time,
        end=clip.end_time,
        crop_position=clip.crop_position,
        srt_path=clip_dir / "clip.srt" if segments and clip.subtitle_enabled else None,
        hook_srt_path=clip_dir / "hook.srt" if clip.hook.strip() else None,
        ass_path=ass_path,
        product_image=product_image,
        layout=layout,
        width=out_w,
        height=out_h,
        fps=config.OUTPUT_FPS,
        preset=str(settings.get("video_preset", "veryfast")),
        crf=str(settings.get("video_crf", "20")),
        burn_subtitles=burn,
        add_hook=add_hook,
        progress_cb=progress,
        keep_ranges=keep,
        logo_image=logo,
    )

    # re-generated footage always goes back to human review
    clip.output_path = str(output)
    clip.rendered_duration = round(out_duration, 3)
    clip.rendered_price = price_now if settings.get("price_badge_enabled", True) else ""
    clip.status = ClipStatus.RENDERED
    clip.captions_stale = False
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
    JobType.ANALYZE: _handle_analyze,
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
        if _cancel_reason(job_id):
            raise JobCancelled()
        now = time.time()
        value = max(0.0, min(1.0, float(value)))
        if value >= 1.0 or now - last_update["t"] >= 0.4 or value - last_update["value"] >= 0.05:
            last_update.update(t=now, value=value)
            job.progress = round(value, 3)
            job.heartbeat_at = datetime.utcnow()
            db.add(job)
            db.commit()

    logger.info("Job %s started (%s)", job.id, job.job_type)
    try:
        handler(job, db, progress)
        if _cancel_reason(job_id):
            # FFmpeg was killed under the job but it unwound without a tick.
            raise JobCancelled()
        job.status = JobStatus.COMPLETED
        job.progress = 1.0
        job.error_message = ""
        job.completed_at = datetime.utcnow()
        db.add(job)
        db.commit()
        logger.info("Job %s completed (%s)", job.id, job.job_type)
        _chain_next(db, job)
        _sync_project_status(db, job.project_id)
    except JobCancelled:
        _record_cancel(db, job_id)
    except Exception as exc:  # noqa: BLE001 - job failures must be recorded, not swallowed
        if _cancel_reason(job_id):
            # A killed FFmpeg surfaces as a VideoError/SignalError: it was a stop.
            _record_cancel(db, job_id)
            return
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
        _clear_cancel(job_id)
        db.close()
        # Whisper/NumPy buffers from a long job should not linger while the
        # next job (often a render) starts.
        import gc

        gc.collect()


def _chain_next(db: Session, job: ProcessingJob) -> None:
    """'Find clips' = transcribe, then analyse, without a second click."""
    try:
        payload = json.loads(job.payload_json or "{}")
    except ValueError:
        payload = {}
    if job.job_type == JobType.TRANSCRIBE and payload.get("then_analyze"):
        enqueue(db, job.project_id, JobType.ANALYZE,
                payload={"use_llm": True, "then_render": bool(payload.get("then_render"))})
    elif job.job_type == JobType.ANALYZE and payload.get("then_render"):
        from app.services import watch_service  # overnight mode: pick the best clips and render them

        project = db.get(Project, job.project_id)
        if project is not None:
            watch_service.pick_and_render(db, project)


def _record_cancel(db: Session, job_id: int) -> None:
    """Persist a stopped job: CANCELLED for the operator, FAILED when stalled."""
    reason = _cancel_reason(job_id) or "user"
    db.rollback()
    job = db.get(ProcessingJob, job_id)
    if job is None:
        return
    now = datetime.utcnow()
    if reason == "stalled":
        job.status = JobStatus.FAILED
        job.error_message = (
            f"Stopped after {STALL_TIMEOUT_SECONDS // 60} minutes without progress - the job "
            "looks stuck. Retry it, or use the manual transcript fallback."
        )
    else:
        job.status = JobStatus.CANCELLED
        job.error_message = "Stopped by the operator."
    job.completed_at = now
    db.add(job)
    if job.job_type == JobType.RENDER_CLIP and job.clip_id:
        clip = db.get(Clip, job.clip_id)
        if clip is not None and clip.status != ClipStatus.APPROVED:
            output = Path(clip.output_path) if clip.output_path else None
            if output is None or not output.exists():
                # Half-written render was removed: back to "chosen, not rendered".
                clip.status = ClipStatus.SELECTED if reason == "user" else ClipStatus.FAILED
                clip.output_path = ""
                clip.last_error = "" if reason == "user" else job.error_message
                clip.updated_at = now
                db.add(clip)
    db.commit()
    logger.warning("Job %s %s (%s)", job_id, job.status.lower(), reason)
    _sync_project_status(db, job.project_id)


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
    last_alive = job.heartbeat_at or job.started_at
    if last_alive is None:
        return False
    if job.started_at and job.heartbeat_at and job.started_at > job.heartbeat_at:
        last_alive = job.started_at  # heartbeat left over from a previous attempt
    elapsed = (now - last_alive).total_seconds()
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
            job.heartbeat_at = job.started_at
            job.error_message = ""
            db.add(job)
            db.commit()
            return job.id
        finally:
            db.close()


def check_running_stall(now: datetime) -> int | None:
    """Ask a RUNNING job without a recent heartbeat to stop. Returns its id."""
    db = SessionLocal()
    try:
        job = db.query(ProcessingJob).filter(ProcessingJob.status == JobStatus.RUNNING).first()
        if job is None:
            return None
        last_alive = job.heartbeat_at or job.started_at
        if last_alive is None or (now - last_alive).total_seconds() < STALL_TIMEOUT_SECONDS:
            return None
        if _cancel_reason(job.id):
            return job.id
        logger.error("Job %s has not reported progress since %s - stopping it", job.id, last_alive)
        request_cancel(job.id, "stalled")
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

    def _watchdog(self) -> None:
        """Stop the RUNNING job when it stops reporting progress.

        The worker thread itself is blocked inside the job, so the stall
        check has to live on a second thread.
        """
        while not self._stop_event.wait(60):
            try:
                check_running_stall(datetime.utcnow())
            except Exception:  # pragma: no cover - defensive
                logger.exception("Stall watchdog failed")

    def run(self) -> None:
        logger.info("Job worker started (one job at a time, polling every %.1fs)", self.poll_interval)
        threading.Thread(target=self._watchdog, name="lts-job-watchdog", daemon=True).start()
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
