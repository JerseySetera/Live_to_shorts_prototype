"""Where a project is, in plain words, and what the operator should do next.

Every page (home, project, review) asks this module instead of re-deriving
the pipeline from statuses, so the wording and the "next step" button are
the same everywhere.

The operator sees four steps:

    1. Video       - add the livestream recording
    2. Find clips  - transcribe + score the selling moments (one button)
    3. Review      - choose clips, render, check and approve each one
    4. Deliver     - build the ZIP for the client
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app import config
from app.models import ClipStatus, Delivery, JobStatus, ProcessingJob, Project, ProjectStatus

PROJECT_LABELS = {
    ProjectStatus.DRAFT: "New",
    ProjectStatus.WAITING_UPLOAD: "Needs video",
    ProjectStatus.UPLOADED: "Video added",
    ProjectStatus.PROCESSING: "Finding clips",
    ProjectStatus.NEEDS_CLIP_SELECTION: "Choose clips",
    ProjectStatus.RENDERING: "Rendering",
    ProjectStatus.NEEDS_REVIEW: "Check clips",
    ProjectStatus.READY_TO_DELIVER: "Ready to deliver",
    ProjectStatus.DELIVERED: "Delivered",
    ProjectStatus.REVISION_REQUESTED: "Changes requested",
    ProjectStatus.FAILED: "Needs attention",
    ProjectStatus.ARCHIVED: "Archived",
}

CLIP_LABELS = {
    ClipStatus.CANDIDATE: "Suggested",
    ClipStatus.SELECTED: "Chosen",
    ClipStatus.RENDERED: "Ready to check",
    ClipStatus.APPROVED: "Approved",
    ClipStatus.REJECTED: "Rejected",
    ClipStatus.FAILED: "Render failed",
}

JOB_LABELS = {
    "transcribe": "Listening to the video",
    "analyze": "Finding the selling moments",
    "highlights": "Finding the selling moments",
    "render_clip": "Rendering clip",
    "package": "Building the ZIP",
}


def project_label(status: str) -> str:
    return PROJECT_LABELS.get(status, str(status or "").replace("_", " ").capitalize())


def clip_label(status: str) -> str:
    return CLIP_LABELS.get(status, str(status or "").capitalize())


@dataclass
class Step:
    key: str
    title: str
    state: str  # done | current | todo | running
    summary: str
    url: str


@dataclass
class Action:
    label: str
    url: str
    method: str = "get"  # "post" = a form button
    hint: str = ""
    busy: bool = False


@dataclass
class Journey:
    steps: list[Step] = field(default_factory=list)
    action: Action | None = None
    counts: dict = field(default_factory=dict)
    running: list[dict] = field(default_factory=list)

    @property
    def current(self) -> Step | None:
        for step in self.steps:
            if step.state in ("current", "running"):
                return step
        return None


def _running_jobs(db: Session, project_id: int) -> list[ProcessingJob]:
    return (
        db.query(ProcessingJob)
        .filter(
            ProcessingJob.project_id == project_id,
            ProcessingJob.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
        )
        .order_by(ProcessingJob.created_at.asc())
        .all()
    )


def build(
    db: Session,
    project: Project,
    *,
    delivery_count: int | None = None,
    active_jobs: list[ProcessingJob] | None = None,
) -> Journey:
    """``delivery_count`` / ``active_jobs`` can be passed in when building
    many cards at once (home page) so it doesn't query per project."""
    pid = project.id
    clips = list(project.clips)
    counts = {
        "suggested": sum(1 for c in clips if c.status == ClipStatus.CANDIDATE),
        "chosen": sum(1 for c in clips if c.status in (ClipStatus.SELECTED, ClipStatus.RENDERED,
                                                         ClipStatus.APPROVED, ClipStatus.FAILED)),
        "to_render": sum(1 for c in clips if c.status in (ClipStatus.SELECTED, ClipStatus.FAILED)),
        "to_check": sum(1 for c in clips if c.status == ClipStatus.RENDERED),
        "approved": sum(1 for c in clips if c.status == ClipStatus.APPROVED),
        "found": sum(1 for c in clips if c.origin == "analysis" or c.status != ClipStatus.CANDIDATE),
    }
    has_video = bool(project.source_video_path)
    has_transcript = bool(project.transcripts)
    deliveries = (
        delivery_count
        if delivery_count is not None
        else db.query(Delivery.id).filter(Delivery.project_id == pid).count()
    )
    delivered = project.status == ProjectStatus.DELIVERED or deliveries > 0
    jobs = active_jobs if active_jobs is not None else _running_jobs(db, pid)
    finding = [j for j in jobs if j.job_type in ("transcribe", "analyze", "highlights")]
    rendering = [j for j in jobs if j.job_type == "render_clip"]
    minimum = config.MIN_DELIVERY_CLIPS

    running = []
    for job in jobs:
        label = JOB_LABELS.get(job.job_type, job.job_type)
        if job.job_type == "transcribe" and float(job.progress or 0) < 0.1:
            from app.services import transcription_service

            if not transcription_service.model_is_downloaded():
                size = config.load_settings().get("whisper_model") or "small"
                mb = transcription_service.MODEL_SIZES_MB.get(size, 500)
                label = f"Downloading the speech model (first time only, about {mb} MB)"
            else:
                label = "Getting speech-to-text ready"
        running.append({
            "id": job.id,
            "label": label,
            "progress": int(round(float(job.progress or 0) * 100)),
            "status": job.status,
        })

    # --- step states -------------------------------------------------------
    video_done = has_video
    find_done = counts["found"] > 0 and not finding
    review_done = counts["approved"] >= minimum and counts["to_render"] == 0 and counts["to_check"] == 0
    deliver_done = delivered and review_done

    def state(done: bool, reachable: bool, busy: bool = False) -> str:
        if busy:
            return "running"
        if done:
            return "done"
        return "current" if reachable else "todo"

    duration = f"{int(project.source_duration // 60)} min" if project.source_duration else ""
    steps = [
        Step("video", "Video", state(video_done, True),
             (f"{duration} recording" if has_video else "Add the livestream recording"),
             f"/projects/{pid}/upload"),
        Step("find", "Find clips", state(find_done, video_done, bool(finding)),
             ("Working on it" if finding else
              f"{counts['found']} moments found" if counts["found"] else
              ("Transcript ready" if has_transcript else "One click, runs on this computer")),
             f"/projects/{pid}#find"),
        Step("review", "Review", state(review_done, find_done, bool(rendering)),
             (f"Rendering {len(rendering)} clip{'s' if len(rendering) != 1 else ''}" if rendering else
              f"{counts['approved']} approved of {counts['chosen']} chosen" if counts["chosen"] else
              "Pick the clips you want"),
             f"/projects/{pid}/clips"),
        Step("deliver", "Deliver", state(deliver_done, review_done),
             ("ZIP built" if deliver_done else
              f"{counts['approved']} clip{'s' if counts['approved'] != 1 else ''} ready" if counts["approved"] else
              "Approve at least one clip"),
             "/deliveries"),
    ]
    # Only the first unfinished step is "current"; later ones wait.
    seen_current = False
    for step in steps:
        if step.state in ("current", "running"):
            if seen_current and step.state == "current":
                step.state = "todo"
            seen_current = True

    # --- the one next action ---------------------------------------------
    if not has_video:
        action = Action("Add the video", f"/projects/{pid}/upload",
                        hint="Upload a file or link one already on this computer.")
    elif finding:
        job = running[0] if running else None
        action = Action("Finding clips…", f"/projects/{pid}#find", busy=True,
                        hint=(f"{job['label']} · {job['progress']}%" if job else "Queued"))
    elif counts["found"] == 0:
        action = Action("Find clips", f"/projects/{pid}/find-clips", method="post",
                        hint="Listens to the video and picks the moments that sell. About a quarter "
                             "of the video's length.")
    elif rendering:
        action = Action("Review clips", f"/projects/{pid}/clips", busy=False,
                        hint=f"Rendering {len(rendering)} clip(s) in the background.")
    elif counts["chosen"] == 0:
        action = Action("Choose clips", f"/projects/{pid}/clips",
                        hint=f"{counts['suggested']} suggested moments are waiting.")
    elif counts["to_render"]:
        action = Action("Review clips", f"/projects/{pid}/clips",
                        hint=f"{counts['to_render']} chosen clip(s) still need rendering.")
    elif counts["to_check"]:
        action = Action("Check rendered clips", f"/projects/{pid}/clips",
                        hint=f"{counts['to_check']} clip(s) waiting for your approval.")
    elif counts["approved"] >= minimum and not delivered:
        action = Action("Build delivery ZIP", f"/projects/{pid}/deliver", method="post",
                        hint=f"Packages the {counts['approved']} approved clip(s) with captions and posting plan.")
    elif delivered:
        action = Action("Open deliveries", "/deliveries", hint="The ZIP is ready to download.")
    else:
        action = Action("Review clips", f"/projects/{pid}/clips")

    return Journey(steps=steps, action=action, counts=counts, running=running)
