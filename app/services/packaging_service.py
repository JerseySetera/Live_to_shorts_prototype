"""Delivery packaging: ZIP of every approved MP4 + CSVs + per-clip captions.

A package is only built from APPROVED clips - rejected clips never ship.
The Clips Kitty model keeps every clip that clears the quality bar, so the
package ships all approved clips and only requires ``MIN_DELIVERY_CLIPS``.
"""

from __future__ import annotations

import csv
import io
import re
import shutil
import zipfile
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app import config
from app.models import Clip, ClipStatus, Delivery, Project, ProjectStatus

CSV_HEADERS = [
    "order",
    "file",
    "title",
    "hook",
    "caption",
    "cta",
    "hashtags",
    "category",
    "product",
    "price",
    "offer",
    "score",
    "layout",
    "start_seconds",
    "end_seconds",
    "duration_seconds",
    "approval_status",
]

POSTING_HEADERS = [
    "order",
    "file",
    "title",
    "caption",
    "hashtags",
    "cta",
    "product",
    "price",
    "offer",
    "score",
    "category",
    "duration_seconds",
]


class DeliveryError(RuntimeError):
    pass


def slugify(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9]+", "-", str(value or "clip")).strip("-").lower()
    return value[:40] or "clip"


def approved_clips(project: Project) -> list[Clip]:
    clips = [c for c in project.clips if c.status == ClipStatus.APPROVED]
    clips.sort(key=lambda c: (c.sort_order, c.start_time))
    return clips


def validate_ready(project: Project, required: int = config.MIN_DELIVERY_CLIPS) -> list[Clip]:
    """Return every approved clip; require at least ``required`` of them."""
    clips = approved_clips(project)
    if len(clips) < required:
        raise DeliveryError(
            f"{required} approved clip(s) are required to deliver. "
            f"This project has {len(clips)} approved."
        )
    missing = [c for c in clips if not (c.output_path and Path(c.output_path).exists())]
    if missing:
        raise DeliveryError(
            "Some approved clips have no rendered video file: "
            + ", ".join(c.title or f"clip {c.id}" for c in missing[:5])
            + ". Re-render them first."
        )
    return clips


def build_csv(project: Project, clips: list[Clip]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_HEADERS)
    for idx, clip in enumerate(clips, start=1):
        writer.writerow(
            [
                idx,
                Path(clip.output_path).name if clip.output_path else "",
                clip.title,
                clip.hook,
                clip.caption,
                clip.cta,
                clip.hashtags,
                clip.category,
                clip.product_name,
                clip.price_text,
                clip.offer_text,
                f"{clip.score:.1f}",
                clip.layout,
                f"{clip.start_time:.3f}",
                f"{clip.end_time:.3f}",
                f"{(clip.rendered_duration or clip.duration):.3f}",
                clip.status,
            ]
        )
    return buffer.getvalue()


def build_posting_plan(project: Project, clips: list[Clip]) -> str:
    """One row per clip: the exact copy to paste into a social post."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(POSTING_HEADERS)
    for idx, clip in enumerate(clips, start=1):
        writer.writerow(
            [
                idx,
                Path(clip.output_path).name if clip.output_path else "",
                clip.title,
                clip.caption,
                clip.hashtags,
                clip.cta,
                clip.product_name,
                clip.price_text,
                clip.offer_text,
                f"{clip.score:.1f}",
                clip.category,
                f"{(clip.rendered_duration or clip.duration):.3f}",
            ]
        )
    return buffer.getvalue()


def readme_text(project: Project, clips: list[Clip]) -> str:
    lines = [
        f"{config.APP_NAME} delivery package",
        f"Project: {project.project_name}",
        f"Client: {project.client.name if project.client else '-'}",
        f"Category: {project.product_category}",
        f"Platform: {project.platform}",
        f"Language: {project.language}",
        f"Packaged: {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}",
        f"Clips: {len(clips)} (9:16 vertical MP4, H.264 + AAC)",
        "",
        "Contents:",
        "  videos/            the rendered vertical clips",
        "  captions/          SRT + ASS caption file per clip (when available)",
        "  clip_titles.csv    full title / hook / caption / CTA / product / score",
        "  posting_plan.csv   copy-paste captions, hashtags and CTAs per clip",
        "  README.txt         this file",
        "",
        "Clips in order:",
    ]
    for idx, clip in enumerate(clips, start=1):
        extra = f" · {clip.price_text}" if clip.price_text else ""
        lines.append(
            f"  {idx:02d}. {clip.title} ({clip.start_time:.1f}s - {clip.end_time:.1f}s)"
            f"{extra} · score {clip.score:.0f}"
        )
    lines.append("")
    lines.append("Generated locally. No automated social publishing is performed by this tool.")
    return "\n".join(lines)


def build_package(project: Project, note: str = "") -> Delivery:
    """Create the ZIP in data/exports and record the delivery row."""
    clips = validate_ready(project)
    exports_dir = config.EXPORTS_DIR
    exports_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    zip_name = f"{slugify(project.project_name)}_{project.id}_{stamp}.zip"
    zip_path = exports_dir / zip_name

    total_size = 0.0
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for idx, clip in enumerate(clips, start=1):
            src = Path(clip.output_path)
            stem = f"{idx:02d}_{slugify(clip.title)}"
            arc = f"videos/{stem}.mp4"
            # stored (no deflate) - MP4s do not compress and it is much faster
            info = zipfile.ZipInfo(arc)
            info.compress_type = zipfile.ZIP_STORED
            info.date_time = datetime.utcnow().timetuple()[:6]
            # Stream in 1 MB blocks: reading a 100 MB clip whole into memory
            # would multiply by the number of approved clips.
            with src.open("rb") as handle, zf.open(info, "w") as dest:
                shutil.copyfileobj(handle, dest, 1024 * 1024)
            total_size += src.stat().st_size

            for suffix in (".srt", ".ass"):
                captions = src.with_suffix(suffix)
                if captions.exists():
                    zf.write(captions, f"captions/{stem}{suffix}")

        for name, body in (
            ("clip_titles.csv", build_csv(project, clips)),
            ("posting_plan.csv", build_posting_plan(project, clips)),
            ("README.txt", readme_text(project, clips)),
        ):
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.date_time = datetime.utcnow().timetuple()[:6]
            zf.writestr(info, body)

    if not zip_path.exists() or zip_path.stat().st_size == 0:
        raise DeliveryError("The ZIP file could not be written to data/exports.")

    return Delivery(
        project_id=project.id,
        zip_path=str(zip_path),
        zip_size=float(zip_path.stat().st_size),
        clip_count=len(clips),
        notes=note,
    )


def mark_delivered(project: Project, delivery: Delivery) -> None:
    project.delivered_at = datetime.utcnow()
    project.status = ProjectStatus.DELIVERED


def delete_package(delivery: Delivery) -> None:
    path = Path(delivery.zip_path)
    if path.exists():
        path.unlink()
