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
            "max_minutes": config.MAX_SOURCE_DURATION_MINUTES,
            "max_hours": config.MAX_SOURCE_DURATION_SECONDS / 3600,
            "upload_dir": str(config.UPLOADS_DIR / f"project_{project.id}"),
            "disk_free": f"{config.disk_free_bytes(config.UPLOADS_DIR) / 1024 ** 3:.1f} GB",
        },
    )


def _is_stored_upload(path: str | Path) -> bool:
    """True only for files this app copied into data/uploads."""
    try:
        Path(path).resolve().relative_to(config.UPLOADS_DIR.resolve())
        return True
    except (ValueError, OSError):
        return False


def _drop_derived_files(project_id: int) -> None:
    """The poster frame and review proxy belong to the old recording."""
    file_service.delete_path(config.THUMBNAILS_DIR / f"project_{project_id}.jpg")
    file_service.drop_proxy(project_id)


def _attach_source(
    db: Session,
    project,
    final_path: Path,
    info: video_service.VideoInfo,
    *,
    archive_previous: bool = True,
) -> None:
    """Point the project at a validated recording (stored or linked)."""
    previous = project.source_video_path
    if archive_previous and previous and Path(previous).exists() and str(final_path) != previous:
        prev = Path(previous)
        # Only files we stored ourselves are renamed; a linked original that
        # lives elsewhere on the computer is left exactly where it is.
        try:
            prev.resolve().relative_to(config.UPLOADS_DIR.resolve())
            archived = prev.with_name(prev.name + ".replaced_" + datetime.utcnow().strftime("%Y%m%d%H%M%S"))
            prev.rename(archived)
        except (ValueError, OSError):
            pass

    project.source_video_path = str(final_path)
    project.source_duration = round(info.duration, 3)
    project.updated_at = datetime.utcnow()
    db.add(project)
    db.commit()
    status_service.sync_status(db, project)

    _drop_derived_files(project.id)
    thumb = config.THUMBNAILS_DIR / f"project_{project.id}.jpg"
    file_service.make_thumbnail(final_path, thumb, seek=min(2.0, info.duration / 2))


def _validate_video(path: Path) -> video_service.VideoInfo:
    info = video_service.probe(path)
    video_service.validate_source_duration(info.duration)
    if not info.width or not info.height:
        raise video_service.VideoError("This file has no readable video stream.")
    return info


def _finalize_upload(db: Session, project, temp_path: Path, original_name: str):
    """Validate a fully written temp file, then move it into place."""
    project_id = project.id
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
        info = _validate_video(temp_path)
    except video_service.VideoError as exc:
        file_service.delete_path(temp_path)
        return redirect_with(f"/projects/{project_id}/upload", err=str(exc))

    # --- store locally, never overwriting anything --------------------------
    upload_dir = file_service.project_upload_dir(project_id)
    final_path = file_service.unique_path(upload_dir, original_name)
    shutil.move(str(temp_path), str(final_path))
    _attach_source(db, project, final_path, info)

    size_mb = info.size / 1024 / 1024
    return redirect_with(
        f"/projects/{project_id}/upload",
        msg=f"Stored {final_path.name} ({info.resolution}, {info.duration/60:.1f} min, {size_mb:.1f} MB).",
    )


def _temp_upload_path(project_id: int, original_name: str) -> Path:
    # Written inside the project's upload folder (same drive as the final
    # location) so the final move is an instant rename, not a second copy.
    folder = file_service.project_upload_dir(project_id)
    stamp = datetime.utcnow().strftime("%Y%m%d%H%M%S%f")
    return folder / f".incoming_{stamp}_{original_name}.partial"


@router.post("/projects/{project_id}/upload/stream")
async def upload_video_stream(request: Request, project_id: int, db: Session = Depends(get_db)):
    """Raw-body upload used by the upload page (no multipart parsing).

    Multipart uploads are first spooled by the server into the system temp
    folder and then copied again - a 6 GB recording cost 12 GB of disk writes
    and the C: drive's free space. This endpoint streams the request body
    straight into the project folder once.
    """
    project = get_project_or_404(db, project_id)
    original_name = file_service.safe_filename(request.query_params.get("filename") or "recording.mp4")
    if not file_service.has_allowed_extension(original_name):
        return redirect_with(
            f"/projects/{project_id}/upload",
            err=f"'{original_name}' is not a supported video. Allowed: "
            + ", ".join(sorted(config.ALLOWED_VIDEO_EXTENSIONS)),
        )
    try:
        expected = int(request.headers.get("content-length") or 0)
    except ValueError:
        expected = 0
    problem = file_service.space_problem(expected, config.UPLOADS_DIR)
    if problem:
        return redirect_with(f"/projects/{project_id}/upload", err=problem)

    temp_path = _temp_upload_path(project_id, original_name)
    try:
        await file_service.save_stream(request.stream(), temp_path)
    except ValueError as exc:
        file_service.delete_path(temp_path)
        return redirect_with(f"/projects/{project_id}/upload", err=str(exc))
    except Exception:  # client went away mid-upload: leave nothing behind
        file_service.delete_path(temp_path)
        raise
    if expected and temp_path.exists() and temp_path.stat().st_size != expected:
        file_service.delete_path(temp_path)
        return redirect_with(
            f"/projects/{project_id}/upload",
            err="The upload was interrupted before the whole file arrived. Please try again.",
        )
    return _finalize_upload(db, project, temp_path, original_name)


@router.post("/projects/{project_id}/upload")
async def upload_video(request: Request, project_id: int, db: Session = Depends(get_db)):
    """Classic multipart form upload (fallback when JavaScript is off)."""
    project = get_project_or_404(db, project_id)
    form = await request.form()
    upload: UploadFile | None = form.get("video_file")  # type: ignore[assignment]
    if upload is None or not getattr(upload, "filename", ""):
        return redirect_with(f"/projects/{project_id}/upload", err="Choose a video file first.")

    original_name = file_service.safe_filename(upload.filename or "recording.mp4")
    if not file_service.has_allowed_extension(original_name):
        await upload.close()
        return redirect_with(
            f"/projects/{project_id}/upload",
            err=f"'{original_name}' is not a supported video. Allowed: "
            + ", ".join(sorted(config.ALLOWED_VIDEO_EXTENSIONS)),
        )

    temp_path = _temp_upload_path(project_id, original_name)
    try:
        await file_service.save_upload(upload, temp_path)
    except ValueError as exc:
        file_service.delete_path(temp_path)
        return redirect_with(f"/projects/{project_id}/upload", err=str(exc))
    finally:
        await upload.close()
    return _finalize_upload(db, project, temp_path, original_name)


@router.post("/projects/{project_id}/upload/link")
async def link_local_video(request: Request, project_id: int, db: Session = Depends(get_db)):
    """Use a recording that is already on this computer - no copy at all.

    The fastest and leanest option for multi-gigabyte livestreams: nothing is
    uploaded or duplicated, the file is only read. It must stay where it is.
    """
    project = get_project_or_404(db, project_id)
    form = await request.form()
    raw = str(form.get("local_path", "") or "").strip().strip('"').strip("'")
    if not raw:
        return redirect_with(f"/projects/{project_id}/upload", err="Paste the full path of the video file.")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        return redirect_with(
            f"/projects/{project_id}/upload",
            err="Use the full path, e.g. C:\\Users\\you\\Videos\\live.mp4 (Shift + right-click the file, 'Copy as path').",
        )
    if not path.is_file():
        return redirect_with(f"/projects/{project_id}/upload", err=f"File not found: {path}")
    if not file_service.has_allowed_extension(path.name):
        return redirect_with(
            f"/projects/{project_id}/upload",
            err=f"'{path.name}' is not a supported video. Allowed: "
            + ", ".join(sorted(config.ALLOWED_VIDEO_EXTENSIONS)),
        )
    try:
        info = _validate_video(path)
    except video_service.VideoError as exc:
        return redirect_with(f"/projects/{project_id}/upload", err=str(exc))

    _attach_source(db, project, path.resolve(), info)
    size_gb = info.size / 1024 ** 3
    return redirect_with(
        f"/projects/{project_id}/upload",
        msg=f"Linked {path.name} ({info.resolution}, {info.duration/60:.1f} min, {size_gb:.2f} GB) "
        "- nothing was copied. Keep the file in place until the project is delivered.",
    )


@router.get("/projects/{project_id}/source-video")
def source_video(project_id: int, db: Session = Depends(get_db)):
    """Stream the project's recording (supports seeking via Range requests).

    The path comes from the database, never from the URL, so this cannot be
    used to read arbitrary files.
    """
    from fastapi import HTTPException
    from fastapi.responses import FileResponse

    project = get_project_or_404(db, project_id)
    path = Path(str(project.source_video_path or ""))
    if not project.source_video_path or not path.is_file():
        raise HTTPException(status_code=404, detail="No recording on this project.")
    if not file_service.has_allowed_extension(path.name):
        raise HTTPException(status_code=403, detail="Not served")
    return FileResponse(path, headers={"Cache-Control": "no-store"})


@router.post("/projects/{project_id}/upload/remove")
def remove_source(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    keep = str(request.query_params.get("keep_file", "0")) == "1"
    path = project.source_video_path
    if path and not _is_stored_upload(path):
        # A linked recording belongs to the operator, not to this app: only
        # forget it, never delete or rename it.
        path = ""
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
    # The poster frame and review proxy belong to the removed source.
    _drop_derived_files(project.id)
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
