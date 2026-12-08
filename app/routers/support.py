"""Beta support: a one-click problem report testers can send back.

The ZIP holds what's needed to diagnose a problem and nothing private:
app log, PC specs, settings, dependency status and recent job errors.
No videos, transcripts, product data or project names.
"""

from __future__ import annotations

import io
import json
import os
import platform
import subprocess
import zipfile
from datetime import datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app import config
from app.database import get_db
from app.models import ProcessingJob, Project

router = APIRouter()

LOG_TAIL_BYTES = 3 * 1024 * 1024  # newest ~3 MB of logs


def _gpu_names() -> list[str]:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_VideoController).Name"],
            capture_output=True, text=True, timeout=8,
        ).stdout
        return [line.strip() for line in out.splitlines() if line.strip()]
    except Exception:  # noqa: BLE001 - optional detail
        return []


def system_summary() -> dict:
    memory = config.memory_info()
    return {
        "app": f"{config.APP_NAME} {config.APP_VERSION}",
        "installed_build": config.FROZEN,
        "created": datetime.now().isoformat(timespec="seconds"),
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "machine": platform.machine(),
        "cpu": platform.processor(),
        "cpu_threads": os.cpu_count(),
        "ram_total_gb": memory.get("total_gb"),
        "ram_free_gb": memory.get("free_gb"),
        "disk_free_gb": round(config.disk_free_bytes() / 1024 ** 3, 1),
        "gpus": _gpu_names(),
        "python": platform.python_version(),
        "ffmpeg": config.ffmpeg_info(),
        "hardware_decode": config.hw_decode_accel() or "off",
        "speech_to_text": config.whisper_available(),
        "local_ai": {k: v for k, v in config.ollama_check().items() if k != "models"},
    }


@router.get("/support/report.zip")
def problem_report(db: Session = Depends(get_db)):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("system.json", json.dumps(system_summary(), indent=2, default=str))
        settings = {k: v for k, v in config.load_settings().items() if "key" not in k and "token" not in k}
        zf.writestr("settings.json", json.dumps(settings, indent=2))

        jobs = db.query(ProcessingJob).order_by(ProcessingJob.id.desc()).limit(40).all()
        zf.writestr("recent_jobs.json", json.dumps([
            {
                "id": j.id, "project": j.project_id, "type": j.job_type, "status": j.status,
                "progress": j.progress, "attempts": j.attempts, "error": j.error_message,
                "started": j.started_at, "finished": j.completed_at,
                "seconds": round(j.runtime_seconds, 1),
            }
            for j in jobs
        ], indent=2, default=str))
        projects = db.query(Project).all()
        zf.writestr("projects.json", json.dumps([
            {"id": p.id, "status": p.status, "video_minutes": round((p.source_duration or 0) / 60, 1),
             "clips": len(p.clips), "language": p.language}
            for p in projects
        ], indent=2))

        # newest log files first, until the budget is used
        budget = LOG_TAIL_BYTES
        logs = sorted(config.LOGS_DIR.glob("app.log*"), key=lambda p: p.stat().st_mtime, reverse=True)
        for log in logs:
            if budget <= 0:
                break
            data = log.read_bytes()[-budget:]
            budget -= len(data)
            zf.writestr(f"logs/{log.name}", data)
        zf.writestr("README.txt", (
            "Live Clip Studio problem report.\n"
            "Contains the app log, PC specs, settings and recent job errors.\n"
            "It does NOT contain videos, transcripts, product details or project names.\n"
        ))
    buffer.seek(0)
    name = f"LiveClipStudio-report-{datetime.now().strftime('%Y%m%d-%H%M')}.zip"
    return StreamingResponse(
        buffer, media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/privacy")
def privacy(request: Request):
    """Plain-language privacy notice (Philippine Data Privacy Act, RA 10173)."""
    from app.deps import render

    return render(request, "privacy.html", {"page_title": "Privacy", "data_dir": str(config.DATA_DIR)})
