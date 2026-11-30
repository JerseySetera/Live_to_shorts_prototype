"""Local video upload: validation, safe storage, thumbnail and metadata."""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Request, UploadFile
from sqlalchemy.orm import Session

from app import config
from app.database import get_db
from app.deps import get_project_or_404, redirect_with, render
from app.services import file_service, status_service, video_service

router = APIRouter()


@router.get("/projects/{project_id}/upload")
def upload_page(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    info = None
    error = None
    if project.source_video_path and Path(project.source_video_path).exists():
        try:
            info = video_service.probe(project.source_video_path)
        except video_service.VideoError as exc:
            error = str(exc)
    thumb = config.THUMBNAILS_DIR / f"project_{project.id}.jpg"
    return render(
        request,
        "upload.html",
        {
            "page_title": f"Upload - {project.project_name}",
            "project": project,
            "info": info,
            "probe_error": error,
            "thumb_exists": thumb.exists(),
            "allowed": sorted(config.ALLOWED_VIDEO_EXTENSIONS),
            "max_minutes": config.MAX_SOURCE_DURATION_SECONDS // 60,
            "upload_dir": str(config.UPLOADS_DIR / f"project_{project.id}"),
        },
    )


@router.post("/projects/{project_id}/upload")
async def upload_video(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    form = await request.form()
    upload: UploadFile | None = form.get("video_file")  # type: ignore[assignment]
    if upload is None or not getattr(upload, "filename", ""):
        return redirect_with(f"/projects/{project_id}/upload", err="Choose a video file first.")

    original_name = file_service.safe_filename(upload.filename or "recording.mp4")
    if not file_service.has_allowed_extension(original_name):
        return redirect_with(
            f"/projects/{project_id}/upload",
            err=f"'{original_name}' is not a supported video. Allowed: "
            + ", ".join(sorted(config.ALLOWED_VIDEO_EXTENSIONS)),
        )

    temp_path = config.TEMP_DIR / f"upload_{project_id}_{datetime.utcnow().strftime('%Y%m%d%H%M%S%f')}_{original_name}"
    try:
        await file_service.save_upload(upload, temp_path)
    except ValueError as exc:
        return redirect_with(f"/projects/{project_id}/upload", err=str(exc))
    finally:
        await upload.close()

    if not temp_path.exists():
        return redirect_with(
            f"/projects/{project_id}/upload",
            err="The upload could not be written to disk - check free space and try again.",
        )
    if temp_path.stat().st_size == 0:
        file_service.delete_path(temp_path)
        return redirect_with(f"/projects/{project_id}/upload", err="The uploaded file is empty.")

    # --- validate with FFprobe BEFORE touching the existing recording -------
    try:
        info = video_service.probe(temp_path)
        video_service.validate_source_duration(info.duration)
        if not info.width or not info.height:
            raise video_service.VideoError("This file has no readable video stream.")
    except video_service.VideoError as exc:
        file_service.delete_path(temp_path)
        return redirect_with(f"/projects/{project_id}/upload", err=str(exc))

    # --- store locally, never overwriting anything --------------------------
    upload_dir = file_service.project_upload_dir(project_id)
    previous = project.source_video_path
    final_path = file_service.unique_path(upload_dir, original_name)
    shutil.move(str(temp_path), str(final_path))

    if previous and Path(previous).exists() and str(final_path) != previous:
        # keep the previous recording on disk, just marked as replaced
        prev = Path(previous)
        archived = prev.with_name(prev.name + ".replaced_" + datetime.utcnow().strftime("%Y%m%d%H%M%S"))
        try:
            prev.rename(archived)
        except OSError:
            pass

    project.source_video_path = str(final_path)
    project.source_duration = round(info.duration, 3)
    project.updated_at = datetime.utcnow()
    db.add(project)
    db.commit()
    status_service.sync_status(db, project)

    thumb = config.THUMBNAILS_DIR / f"project_{project.id}.jpg"
    file_service.make_thumbnail(final_path, thumb, seek=min(2.0, info.duration / 2))

    size_mb = info.size / 1024 / 1024
    return redirect_with(
        f"/projects/{project_id}/upload",
        msg=f"Stored {final_path.name} ({info.resolution}, {info.duration/60:.1f} min, {size_mb:.1f} MB).",
    )


@router.post("/projects/{project_id}/upload/remove")
def remove_source(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    keep = str(request.query_params.get("keep_file", "0")) == "1"
    path = project.source_video_path
    if path and not keep:
        file_service.delete_path(path)
    elif path and keep:
        archived = Path(path).with_name(Path(path).name + ".disabled")
        try:
            Path(path).rename(archived)
        except OSError:
            pass
    project.source_video_path = ""
    project.source_duration = 0.0
    project.updated_at = datetime.utcnow()
    db.add(project)
    db.commit()
    status_service.sync_status(db, project)
    # The poster frame belongs to the removed source: drop it too.
    file_service.delete_path(config.THUMBNAILS_DIR / f"project_{project.id}.jpg")
    return redirect_with(
        f"/projects/{project_id}/upload",
        msg="Source video removed from the project." + ("" if not keep else " (file kept on disk)"),
    )


@router.post("/projects/{project_id}/upload/reprobe")
def reprobe(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    if not project.source_video_path:
        return redirect_with(f"/projects/{project_id}/upload", err="No source video on this project yet.")
    try:
        info = video_service.probe(project.source_video_path)
    except video_service.VideoError as exc:
        return redirect_with(f"/projects/{project_id}/upload", err=str(exc))
    project.source_duration = round(info.duration, 3)
    project.updated_at = datetime.utcnow()
    db.add(project)
    db.commit()
    thumb = config.THUMBNAILS_DIR / f"project_{project.id}.jpg"
    file_service.make_thumbnail(project.source_video_path, thumb, seek=min(2.0, info.duration / 2))
    return redirect_with(f"/projects/{project_id}/upload", msg="Metadata refreshed.")
