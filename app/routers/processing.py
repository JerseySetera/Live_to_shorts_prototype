"""Transcription, AI highlight jobs, and the local job queue JSON API."""

from __future__ import annotations

import html
import json
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from sqlalchemy.orm import Session

from app import config
from app.database import get_db
from app.deps import get_project_or_404, redirect_with, render, status_class
from app.models import Clip, JobStatus, ProcessingJob, Project, Transcript
from app.services import (
    job_service,
    status_service,
    subtitle_service,
    transcription_service,
)

router = APIRouter()


def _sync(db: Session, project: Project) -> None:
    project.updated_at = datetime.utcnow()
    db.add(project)
    db.commit()
    status_service.sync_status(db, project)


# ------------------------------------------------------------ transcription --


@router.post("/projects/{project_id}/transcribe")
def start_transcription(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    if not project.source_video_path:
        return redirect_with(f"/projects/{project_id}/upload", err="Upload the recording first.")
    if not config.ffmpeg_info()["available"]:
        return redirect_with(
            f"/projects/{project_id}", err="FFmpeg/FFprobe not found - install FFmpeg (see README)."
        )
    avail = transcription_service.available()
    if not avail.get("available"):
        return redirect_with(
            f"/projects/{project_id}",
            err=avail.get("message") + " Use 'Paste transcript' or 'Import SRT' below instead.",
        )
    job = job_service.enqueue(db, project.id, "transcribe", payload={"language": project.language})
    return redirect_with(
        f"/projects/{project_id}",
        msg=f"Transcription job #{job.id} queued (local Whisper). Progress is shown on this page.",
    )


@router.post("/projects/{project_id}/transcript/manual")
async def manual_transcript(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    form = await request.form()
    text = str(form.get("transcript_text", "") or "").strip()
    if not text:
        return redirect_with(f"/projects/{project_id}", err="The transcript box is empty.")
    try:
        _, segments, srt_path = transcription_service.save_manual_transcript(
            text, project.id, project.source_duration or 60.0
        )
    except ValueError as exc:
        return redirect_with(f"/projects/{project_id}", err=str(exc))

    transcription_service.replace_transcript(
        db,
        project,
        text=subtitle_service.segments_to_text(segments),
        segments=segments,
        srt_path=srt_path,
        origin="manual",
    )
    _sync(db, project)
    return redirect_with(
        f"/projects/{project_id}",
        msg=f"Transcript saved ({len(segments)} segments, timing estimated from the text).",
    )


@router.post("/projects/{project_id}/transcript/srt")
async def import_srt(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    form = await request.form()
    upload: UploadFile | None = form.get("srt_file")  # type: ignore[assignment]
    if upload is None or not getattr(upload, "filename", ""):
        return redirect_with(f"/projects/{project_id}", err="Choose an .srt file first.")
    content = (await upload.read()).decode("utf-8", errors="replace")
    await upload.close()
    try:
        _, segments, srt_path = transcription_service.import_srt(content, project.id, project.source_duration)
    except ValueError as exc:
        return redirect_with(f"/projects/{project_id}", err=str(exc))

    transcription_service.replace_transcript(
        db,
        project,
        text=subtitle_service.segments_to_text(segments),
        segments=segments,
        srt_path=srt_path,
        origin="srt",
    )
    _sync(db, project)
    return redirect_with(f"/projects/{project_id}", msg=f"Imported {len(segments)} subtitle cues from the SRT.")


@router.post("/projects/{project_id}/transcript/delete")
def delete_transcript(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    # Bulk delete + expire (same pattern as replace_transcript): deleting a
    # child that is already loaded in project.transcripts leaves a stale
    # object in the identity map, and _sync's db.add(project) then cascades
    # into it and raises InvalidRequestError ("Instance has been deleted").
    db.query(Transcript).filter(Transcript.project_id == project.id).delete(
        synchronize_session="fetch"
    )
    db.expire(project, ["transcripts"])
    _sync(db, project)
    return redirect_with(f"/projects/{project_id}", msg="Transcript removed.")


@router.post("/projects/{project_id}/find-clips")
def find_clips(request: Request, project_id: int, db: Session = Depends(get_db)):
    """One button: transcribe (if needed), then find the selling moments."""
    project = get_project_or_404(db, project_id)
    if not project.source_video_path:
        return redirect_with(f"/projects/{project_id}/upload", err="Add the video first.")
    if project.transcript is not None:
        job_service.enqueue(db, project.id, "analyze", payload={"use_llm": True})
        return redirect_with(
            f"/projects/{project_id}",
            msg="Finding the selling moments. This takes a few minutes; you can leave this page.",
        )
    if not config.ffmpeg_info()["available"]:
        return redirect_with(f"/projects/{project_id}", err="FFmpeg is missing - see Settings > System check.")
    avail = transcription_service.available()
    if not avail.get("available"):
        return redirect_with(
            f"/projects/{project_id}",
            err="Speech-to-text is not installed on this computer. Open 'Add a transcript yourself' "
            "below and paste the text or import an .srt file.",
        )
    job_service.enqueue(
        db, project.id, "transcribe", payload={"language": project.language, "then_analyze": True}
    )
    minutes = max(1, int(round((project.source_duration or 0) / 60 / 4)))
    return redirect_with(
        f"/projects/{project_id}",
        msg=f"Finding clips: first listening to the video (about {minutes} min), then picking the "
        "moments that sell. You can leave this page.",
    )


# ---------------------------------------------------------------- analysis --
# The live-selling auto-clipper. It needs only a transcript: audio/visual
# signals, chat replay and the product catalog are all optional and degrade
# gracefully. Ollama is an optional copy polish, never a requirement.


@router.post("/projects/{project_id}/analyze")
async def start_analysis(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    if project.transcript is None:
        return redirect_with(f"/projects/{project_id}", err="Transcribe or paste the transcript first.")

    form = await request.form()
    payload: dict = {"use_llm": str(form.get("use_llm", "1") or "1") in ("1", "on", "true", "yes")}
    quality = str(form.get("quality_bar", "") or "").strip()
    if quality.isdigit():
        payload["quality_bar"] = max(0, min(100, int(quality)))
    max_candidates = str(form.get("max_candidates", "") or "").strip()
    if max_candidates.isdigit():
        payload["max_candidates"] = max(1, min(200, int(max_candidates)))

    job = job_service.enqueue(db, project.id, "analyze", payload=payload)
    return redirect_with(
        f"/projects/{project_id}/clips",
        msg=f"Analysis job #{job.id} queued. It scores the transcript, room signals, "
        "chat replay and product catalog, then keeps every moment above the quality bar.",
    )


# Kept as a compatibility alias: older links used /highlights.
@router.post("/projects/{project_id}/highlights")
async def start_highlights(request: Request, project_id: int, db: Session = Depends(get_db)):
    return await start_analysis(request, project_id, db)


@router.post("/projects/{project_id}/highlights/discard")
def discard_candidates(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    # Bulk delete + expire: same identity-map pitfall as delete_transcript.
    removed = (
        db.query(Clip)
        .filter(
            Clip.project_id == project.id,
            Clip.status.in_(["CANDIDATE", "REJECTED"]),
        )
        .delete(synchronize_session="fetch")
    )
    db.expire(project, ["clips"])
    _sync(db, project)
    return redirect_with(f"/projects/{project_id}", msg=f"Removed {removed} unselected candidate clip(s).")


# --------------------------------------------------------------- job API -----


def _job_dict(job) -> dict:
    return {
        "id": job.id,
        "project_id": job.project_id,
        "clip_id": job.clip_id,
        "job_type": job.job_type,
        "status": job.status,
        "progress": round(float(job.progress or 0), 3),
        "attempts": job.attempts,
        "error_message": job.error_message or "",
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
        "runtime_seconds": round(job.runtime_seconds, 1),
    }


@router.get("/api/jobs")
def api_jobs(project_id: int | None = None, active_only: bool = False, db: Session = Depends(get_db)):
    query = db.query(ProcessingJob)
    if project_id:
        query = query.filter(ProcessingJob.project_id == project_id)
    if active_only:
        query = query.filter(ProcessingJob.status.in_([JobStatus.PENDING, JobStatus.RUNNING]))
    jobs = query.order_by(ProcessingJob.created_at.desc()).limit(50).all()
    return [_job_dict(j) for j in jobs]


@router.get("/api/jobs/{job_id}")
def api_job(job_id: int, db: Session = Depends(get_db)):
    job = db.get(ProcessingJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return _job_dict(job)


@router.post("/jobs/{job_id}/retry")
def retry_job(request: Request, job_id: int, db: Session = Depends(get_db)):
    job = db.get(ProcessingJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    job_service.retry(db, job)
    return redirect_with(f"/projects/{job.project_id}", msg=f"Job #{job.id} requeued.")


@router.post("/jobs/{job_id}/cancel")
def cancel_job(request: Request, job_id: int, db: Session = Depends(get_db)):
    job = db.get(ProcessingJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    was_running = job.status == JobStatus.RUNNING
    job_service.cancel(db, job)
    if was_running:
        return redirect_with(
            f"/projects/{job.project_id}",
            msg="Stopping. It ends at the next safe point, usually within a minute. "
            "A speech-model download finishes first.",
        )
    return redirect_with(f"/projects/{job.project_id}", msg=f"Job #{job.id} cancelled.")


@router.get("/api/health")
def api_health():
    return {
        "app": config.APP_NAME,
        "version": config.APP_VERSION,
        "ffmpeg": config.ffmpeg_info(),
        "whisper": config.whisper_available(),
        "ollama": config.ollama_check(),
        "memory": config.memory_info(),
        "disk_free_gb": round(config.disk_free_bytes() / 1024 ** 3, 1),
        "hardware_decode": config.hw_decode_accel() or "off",
        "data_dir": str(config.DATA_DIR),
        "settings": {k: v for k, v in config.load_settings().items() if "key" not in k and "token" not in k},
    }


# ------------------------------------------------------------ HTML partials --

_JOB_BADGE = {
    "PENDING": "pill",
    "RUNNING": "pill pill-info",
    "COMPLETED": "pill pill-ok",
    "FAILED": "pill pill-err",
    "CANCELLED": "pill",
}

_JOB_LABEL = {
    "transcribe": "Transcribing audio (Whisper)",
    "highlights": "Analysing live-selling moments",
    "analyze": "Analysing live-selling moments",
    "render_clip": "Rendering vertical clip",
    "package": "Building delivery ZIP",
}


def _jobs_fragment(db: Session, project_id: int | None) -> str:
    """Small HTML block refreshed by htmx while jobs are running."""
    query = db.query(ProcessingJob)
    if project_id:
        query = query.filter(ProcessingJob.project_id == project_id)
    jobs = query.order_by(ProcessingJob.created_at.desc()).limit(8).all()
    if not jobs:
        return '<div class="note">No processing jobs yet for this project.</div>'

    rows = []
    for job in jobs:
        pct = int(round(float(job.progress or 0) * 100))
        cls = _JOB_BADGE.get(job.status, "pill")
        label = _JOB_LABEL.get(job.job_type, job.job_type)
        title = f"Job #{job.id} · {label}"
        if not project_id:
            proj = db.get(Project, job.project_id)
            if proj:
                title = f"{proj.project_name} · {label} #{job.id}"
        if job.clip_id:
            clip = db.get(Clip, job.clip_id)
            if clip:
                title += f" · {clip.title}"
        action = ""
        if job.status == "FAILED":
            action = (
                f'<form method="post" action="/jobs/{job.id}/retry" style="display:inline">'
                f'<button class="btn btn-sm btn-warn">Retry</button></form>'
            )
        elif job.status == "PENDING":
            action = (
                f'<form method="post" action="/jobs/{job.id}/cancel" style="display:inline">'
                f'<button class="btn btn-sm btn-ghost">Cancel</button></form>'
            )
        elif job.status == "RUNNING":
            action = (
                f'<form method="post" action="/jobs/{job.id}/cancel" style="display:inline" '
                f'data-confirm="Stop this running job? Work done so far in this step is discarded.">'
                f'<button class="btn btn-sm btn-ghost">Stop</button></form>'
            )
        error = ""
        if job.error_message:
            error = f'<div class="job-sub" style="color:#ffb3b6">{html.escape(job.error_message[:220])}</div>'
            if job.status == "FAILED":
                error += ('<div class="job-sub"><a href="/support/report.zip">Save a problem report</a>'
                          ' to send with this error.</div>')
        rows.append(
            f"""
            <div class="job-row" data-job-id="{job.id}" data-status="{job.status}">
              <div class="job-meta">
                <div class="job-title">{html.escape(title)}</div>
                <div class="job-sub">attempts {job.attempts}
                  {'· started ' + job.started_at.strftime('%H:%M:%S') if job.started_at else ''}
                  {'· ' + f'{job.runtime_seconds:.1f}s' if job.runtime_seconds else ''}</div>
                {error}
              </div>
              <div class="job-progress">
                <div class="progress {'' if job.status != 'RUNNING' else 'indeterminate' if job.progress < 0.02 else ''}">
                  <i style="width:{pct}%"></i>
                </div>
              </div>
              <div class="job-pct">{pct}%</div>
              <span class="{cls}">{job.status}</span>
              {action}
            </div>
            """
        )
    return "".join(rows)


@router.get("/partials/jobs")
def partial_jobs_all(project_id: int | None = None, db: Session = Depends(get_db)):
    from fastapi.responses import HTMLResponse

    if project_id:
        get_project_or_404(db, project_id)
    return HTMLResponse(_jobs_fragment(db, project_id))


@router.get("/partials/jobs/{project_id}")
def partial_jobs(project_id: int, db: Session = Depends(get_db)):
    from fastapi.responses import HTMLResponse

    get_project_or_404(db, project_id)
    return HTMLResponse(_jobs_fragment(db, project_id))


@router.get("/partials/status/{project_id}")
def partial_status(project_id: int, db: Session = Depends(get_db)):
    from fastapi.responses import HTMLResponse

    project = get_project_or_404(db, project_id)
    status_service.sync_status(db, project)
    chosen = [c for c in project.clips if c.status in ("SELECTED", "RENDERED", "APPROVED")]
    approved = [c for c in chosen if c.status == "APPROVED"]
    html = f"""
    <span class="pill {status_class(project.status)}">{project.status.replace('_', ' ')}</span>
    <span class="pill pill-info">{len(chosen)} selected</span>
    <span class="pill pill-ok">{len(approved)} approved</span>
    """
    return HTMLResponse(html)


@router.get("/api/transcript/{project_id}")
def api_transcript(project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    transcript = project.transcript
    if transcript is None:
        return {"segments": [], "text": "", "origin": None}
    return {
        "segments": subtitle_service.load_json_segments(transcript.segments_json),
        "text": transcript.transcript_text,
        "origin": transcript.origin,
    }


@router.get("/api/projects/{project_id}/clips")
def api_project_clips(project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    return [
        {
            "id": c.id,
            "title": c.title,
            "start": c.start_time,
            "end": c.end_time,
            "duration": c.duration,
            "status": c.status,
            "category": c.category,
            "hook": c.hook,
            "caption": c.caption,
            "cta": c.cta,
            "crop_position": c.crop_position,
            "subtitle_enabled": c.subtitle_enabled,
            "origin": c.origin,
            "output_path": c.output_path,
            "score": c.score,
            "layout": c.layout,
            "product_name": c.product_name,
            "price_text": c.price_text,
            "offer_text": c.offer_text,
            "badge_text": c.badge_text,
            "hashtags": c.hashtags,
            "chat_evidence": c.chat_evidence,
        }
        for c in sorted(project.clips, key=lambda c: (c.sort_order, c.start_time))
    ]
