"""Transcript editor: fix wrong words, then re-render the clips that show them."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import get_project_or_404, redirect_with, render, review_video_url
from app.models import ClipStatus
from app.services import (
    brand_service,
    job_service,
    status_service,
    subtitle_service,
    transcript_edit_service as edits_service,
)

router = APIRouter()

PAGE_SIZE = 120


def _back(project_id: int, form) -> str:
    url = f"/projects/{project_id}/transcript"
    params = [f"{k}={form.get(k)}" for k in ("q", "start", "end", "page") if form.get(k)]
    return url + ("?" + "&".join(params) if params else "")


@router.get("/projects/{project_id}/transcript")
def editor(request: Request, project_id: int, q: str = "", start: float | None = None, end: float | None = None,
           page: int = 1, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    transcript = project.transcript
    segments = subtitle_service.load_json_segments(transcript.segments_json) if transcript else []
    rows = list(enumerate(segments))
    if start is not None and end is not None:  # opened from a clip: just its lines (plus a little context)
        rows = [(i, s) for i, s in rows if float(s["end"]) > start - 3 and float(s["start"]) < end + 3]
    if q.strip():
        needle = q.strip().lower()
        rows = [(i, s) for i, s in rows if needle in str(s.get("text", "")).lower()]
    pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, pages))
    stale = edits_service.stale_clips(project)
    clip = None
    if start is not None:
        clip = next((c for c in project.clips if abs(c.start_time - start) < 0.01), None)
    return render(request, "transcript_editor.html", {
        "page_title": f"Fix words · {project.project_name}",
        "project": project,
        "transcript": transcript,
        "rows": rows[(page - 1) * PAGE_SIZE: page * PAGE_SIZE],
        "total": len(segments),
        "matches": len(rows),
        "q": q,
        "start": start,
        "end": end,
        "page": page,
        "pages": pages,
        "stale": stale,
        "clip": clip,
        "video_url": review_video_url(project) if project.source_video_path else "",
        "has_brand": project.client is not None,
    })


@router.post("/projects/{project_id}/transcript/edit")
async def save_edits(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    transcript = project.transcript
    form = await request.form()
    if not transcript:
        return redirect_with(f"/projects/{project_id}", err="There is no transcript to edit yet.")
    segments = subtitle_service.load_json_segments(transcript.segments_json)
    changes: dict[int, str] = {}
    for key, value in form.items():
        if key.startswith("seg_") and key[4:].isdigit():
            index = int(key[4:])
            if 0 <= index < len(segments):
                changes[index] = str(value)[:1000]
    new_segments, changed = edits_service.apply_edits(segments, changes)
    if not changed:
        return redirect_with(_back(project_id, form), msg="No changes to save.")
    stale = edits_service.save(db, project, transcript, new_segments, changed)
    return redirect_with(
        _back(project_id, form),
        msg=f"Saved {len(changed)} line(s)."
        + (f" {len(stale)} finished clip(s) show these words: press 'Re-render' to update them." if stale else ""),
    )


@router.post("/projects/{project_id}/transcript/replace")
async def replace_all(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = get_project_or_404(db, project_id)
    transcript = project.transcript
    form = await request.form()
    find = str(form.get("find") or "").strip()[:80]
    replace = str(form.get("replace") or "").strip()[:80]
    if not transcript or not find:
        return redirect_with(_back(project_id, form), err="Type the wrong word to look for.")
    segments = subtitle_service.load_json_segments(transcript.segments_json)
    changes, count = edits_service.replace_everywhere(segments, find, replace)
    remembered = ""
    if form.get("remember") and project.client is not None and replace:
        fixes = brand_service.parse_fixes(project.client.word_fixes)
        if fixes.get(find.lower()) != replace:
            project.client.word_fixes = (project.client.word_fixes.rstrip() + f"\n{find} = {replace}").strip()
            db.add(project.client)
            remembered = f" Remembered for every {project.client.name} live."
    if not changes:
        db.commit()
        return redirect_with(_back(project_id, form), msg=f'"{find}" was not found.{remembered}')
    new_segments, changed = edits_service.apply_edits(segments, changes)
    stale = edits_service.save(db, project, transcript, new_segments, changed)
    return redirect_with(
        _back(project_id, form),
        msg=f'Replaced "{find}" with "{replace or "(nothing)"}" {count} time(s).{remembered}'
        + (f" {len(stale)} finished clip(s) need a re-render." if stale else ""),
    )


@router.post("/projects/{project_id}/clips/rerender-captions")
def rerender_captions(project_id: int, db: Session = Depends(get_db)):
    """Re-render every clip whose captions changed. Approved ones need approving again."""
    project = get_project_or_404(db, project_id)
    stale = edits_service.stale_clips(project)
    if not stale:
        return redirect_with(f"/projects/{project_id}/clips", msg="Every clip already has the latest words.")
    for clip in stale:
        clip.status = ClipStatus.SELECTED
        clip.updated_at = datetime.utcnow()
        db.add(clip)
    db.commit()
    job_service.enqueue_many(db, project.id, "render_clip", [c.id for c in stale])
    status_service.sync_status(db, project)
    return redirect_with(
        f"/projects/{project_id}/clips",
        msg=f"Re-rendering {len(stale)} clip(s) with the fixed words. Approve them again when they're ready.",
    )
