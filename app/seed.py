"""Deliberate demo data.

Everything created here is clearly marked:
  * project.is_demo = True        -> the UI shows a DEMO badge
  * transcript.origin = "demo"     -> the transcript is synthetic sample text
  * clip.origin = "demo"           -> the suggestions are hand-written samples

Nothing here pretends to be AI output: no model is called during seeding.
The optional video, renders and ZIP are produced by the real FFmpeg pipeline.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app import config
from app.models import (
    Clip,
    ClipStatus,
    Client,
    Expense,
    ProcessingJob,
    Project,
    ProjectStatus,
    Transcript,
)
from app.services import job_service, status_service, subtitle_service, video_service

DEMO_DURATION = 240  # seconds

DEMO_SENTENCES = [
    "Welcome back everyone, tonight we are showing our new limited edition graphic tee.",
    "Let me bring the camera closer so you can see the fabric weave up close.",
    "This one is a hundred percent cotton, thick but still breathable for our tropical weather.",
    "The print is water based, so it does not feel like plastic on your chest.",
    "Can you show the stitching on the shoulder? Yes, double stitched right there.",
    "A lot of you are asking if it shrinks after washing, let's talk about that.",
    "Turn inside out and cold wash, and it will not shrink more than a little.",
    "What sizes do we have? We carry small up to double extra large.",
    "If you are between sizes, size up because the cut is a regular fit, not oversized.",
    "How does it compare to the one we sold last month? Let's put them side by side.",
    "The older one had a single print, this version has a front and back print.",
    "The old fabric was lighter, this one is slightly heavier at one hundred eighty grams.",
    "Someone is asking about the color fastness, let's do a quick rub test.",
    "You can see the color does not transfer onto the white cloth.",
    "Let me fold it so you can see how much space it takes in a drawer.",
    "It folds small, so it is easy to ship if you are ordering for reselling.",
    "Here is the neckline, it is ribbed so it keeps its shape.",
    "We pre shrink the fabric before sewing, that is why the fit stays consistent.",
    "Can we show it with jeans? Sure, let's style it casually.",
    "This colorway is our best seller from the last drop.",
    "We only produced a limited number for this live session.",
    "If the size you want is in the cart, check out now because we do not restock this week.",
    "Let's answer a question from the chat: is this unisex? Yes, it is.",
    "Someone asked if they can use it for the gym, absolutely, the cotton breathes.",
    "Here is the care label, we print it on the side so it does not scratch your neck.",
    "Let's compare the weight on the scale so you can see the difference.",
    "Two hundred ten grams with the print, that is a solid tee.",
    "Do we have a bundle? Yes, if you take two pieces today you get a better price.",
    "Let's show the packaging so you know how it will arrive.",
    "It comes folded in a recyclable poly bag with a card inside.",
    "Another question: can I pick up in store? Yes, our Makati branch accepts pickups.",
    "Let's do one more close up of the back print before we move on.",
    "The design was made by a local artist from Cebu.",
    "We printed it in small batches so the quality stays consistent.",
    "If you are just joining, we are showing the limited edition tee right now.",
    "Here is the sleeve length, it sits right at the middle of the upper arm.",
    "The hem is straight, so it looks good tucked or untucked.",
    "Thank you for the questions, keep them coming in the chat.",
    "We will show the sizing chart one more time before we wrap this up.",
    "That is everything for this piece, let's move to the next item.",
]

DEMO_CANDIDATES = [
    # (start, duration, category, title, hook, caption, cta)
    (4, 30, "Product demonstration", "Fabric close-up: what this tee is made of",
     "Look at this fabric up close", "100% cotton, thick but breathable.",
     "Comment your size and we'll check stock."),
    (34, 25, "Customer FAQ", "Does it shrink after washing?",
     "Will this shrink? Here's the truth", "Wash inside out, cold water, minimal shrink.",
     "Save this before your next laundry day."),
    (58, 30, "Product comparison", "Old vs new: what actually changed",
     "Old version vs new version", "Heavier fabric, front and back print.",
     "Tap the cart for the new drop."),
    (88, 20, "Product demonstration", "Color fastness rub test",
     "Does the color transfer? Let's test it", "Rubbed on white cloth - no transfer.",
     "Order now, limited run only."),
    (110, 22, "Interesting explanation", "How much space it takes when folded",
     "Folds this small - watch", "Compact fold, easy to ship or store.",
     "Message us for reseller orders."),
    (134, 28, "Product benefit", "Ribbed neckline that keeps its shape",
     "The neck won't stretch out", "Ribbed collar + pre-shrunk fabric.",
     "Add to cart before we sell out."),
    (160, 25, "Genuine offer", "Bundle deal mentioned on stream",
     "Two pieces = better price", "Bundle pricing available today only.",
     "Grab the two-piece bundle."),
    (186, 26, "Product demonstration", "Unboxing: how it arrives",
     "This is exactly how it ships", "Recyclable poly bag + artist card inside.",
     "Order today, ships within 24 hours."),
    (20, 24, "Product comparison", "Weight check on the scale",
     "Weighing it live on camera", "210g with print - a solid tee.",
     "See the full spec in the caption."),
    (70, 26, "Customer FAQ", "Is it unisex and can I wear it to the gym?",
     "Unisex? Gym-ready? Yes", "Regular fit, breathable cotton for any activity.",
     "Drop your questions below."),
    (100, 21, "Product demonstration", "Sleeve length and hem fit",
     "Sleeve sits right here", "Straight hem, tucked or untucked.",
     "Check the sizing chart in our bio."),
    (150, 24, "Interesting explanation", "Why we pre-shrink before sewing",
     "Why we pre-shrink every panel", "Consistent fit wash after wash.",
     "Follow for more behind-the-scenes."),
    (178, 25, "Product benefit", "Local artist collaboration print",
     "A local artist designed this", "Small batch printing, consistent quality.",
     "Support local - tap to order."),
    (196, 32, "Genuine offer", "Store pickup option",
     "Prefer pickup? We've got you", "Makati branch accepts pickups.",
     "Message the page to reserve."),
]

DEMO_EXPENSES = [
    ("Labour", "Editor time for demo project", 450.0),
    ("Internet / data", "Mobile data used while uploading", 75.0),
    ("Processing / compute", "Local machine electricity", 40.0),
]


def _ensure_demo_video() -> tuple[Path, float]:
    """Generate a real (synthetic) MP4 so the whole pipeline can be exercised."""
    folder = config.UPLOADS_DIR / "demo"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "demo_livestream.mp4"
    if target.exists() and target.stat().st_size > 100_000:
        info = video_service.probe(target)
        return target, info.duration

    ffmpeg = config.find_binary("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to generate the demo video.")

    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate=30:duration={DEMO_DURATION}",
        "-f", "lavfi", "-i", f"sine=frequency=330:sample_rate=44100:duration={DEMO_DURATION}",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k",
        "-shortest", "-movflags", "+faststart",
        str(target),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    if proc.returncode != 0 or not target.exists():
        raise RuntimeError(f"Could not create the demo video: {(proc.stderr or '')[:400]}")
    return target, DEMO_DURATION


def _demo_segments(duration: float) -> list[dict]:
    sentences = DEMO_SENTENCES
    per = duration / len(sentences)
    segments = []
    for idx, sentence in enumerate(sentences):
        start = round(idx * per, 3)
        end = round(duration if idx == len(sentences) - 1 else (idx + 1) * per, 3)
        segments.append({"start": start, "end": end, "text": sentence})
    return segments


def _evidence(segments: list[dict], start: float, end: float) -> str:
    return " ".join(s["text"] for s in segments if s["end"] > start and s["start"] < end).strip()


def seed_demo(db: Session, full: bool = False) -> str:
    existing = db.query(Project).filter(Project.is_demo.is_(True)).first()
    if existing is not None:
        return f"Demo data already present (project #{existing.id} '{existing.project_name}'). Nothing changed."

    from app.services import file_service

    # ---------------------------------------------------------------- client
    client = Client(
        name="DEMO - Juan Dela Cruz (sample client)",
        contact="demo.sample@example.com",
    )
    db.add(client)
    db.commit()
    db.refresh(client)

    # ------------------------------------------------------------ main video
    video_path, duration = _ensure_demo_video()

    project = Project(
        client_id=client.id,
        project_name="DEMO - SNOWTEE Limited Edition Livestream",
        product_category="Fashion & Apparel",
        product_details=(
            "Limited edition graphic tee. 100% cotton, water based print, regular fit, "
            "sizes S-2XL, front and back print, available in bundles, Makati store pickup available. "
            "(Sample data for the LIVE-to-Shorts prototype - not a real listing.)"
        ),
        language="Taglish",
        package_price=config.DEFAULT_PACKAGE_PRICE,
        status=ProjectStatus.DRAFT,
        source_permission=True,
        music_rights_confirmed=True,
        source_video_path=str(video_path),
        source_duration=round(duration, 3),
        is_demo=True,
        deadline=datetime.utcnow().replace(microsecond=0),
    )
    db.add(project)
    db.commit()
    db.refresh(project)

    # ------------------------------------------------------------ transcript
    segments = _demo_segments(duration)
    text = subtitle_service.segments_to_text(segments)
    text = "[DEMO TRANSCRIPT - synthetic sample text, not a real recording] " + text
    srt_path = subtitle_service.save_project_srt(project.id, segments)
    db.add(
        Transcript(
            project_id=project.id,
            transcript_text=text,
            segments_json=json.dumps(segments, ensure_ascii=False),
            srt_path=str(srt_path),
            origin="demo",
        )
    )

    # ------------------------------------------------- hand written candidates
    for order, (start, dur, category, title, hook, caption, cta) in enumerate(DEMO_CANDIDATES, start=1):
        end = min(start + dur, duration)
        db.add(
            Clip(
                project_id=project.id,
                start_time=float(start),
                end_time=float(end),
                category=category,
                title=title,
                hook=hook,
                caption=caption,
                cta=cta,
                transcript_evidence=_evidence(segments, start, end),
                explanation="Hand-written sample suggestion shipped with the demo data.",
                status=ClipStatus.CANDIDATE,
                origin="demo",
                crop_position="center",
                subtitle_enabled=True,
                sort_order=order,
            )
        )

    for category, description, amount in DEMO_EXPENSES:
        db.add(Expense(project_id=project.id, category=category, description=description, amount=amount))

    # --------------------------------------------------- secondary projects --
    draft = Project(
        client_id=client.id,
        project_name="DEMO - Home Coffee Maker Livestream",
        product_category="Home & Living",
        product_details="Sample project with no footage yet.",
        language="English",
        package_price=config.DEFAULT_PACKAGE_PRICE,
        status=ProjectStatus.DRAFT,
        is_demo=True,
    )
    db.add(draft)
    archived = Project(
        client_id=client.id,
        project_name="DEMO - Archived Phone Case Session",
        product_category="Electronics & Gadgets",
        product_details="Older sample order kept for history.",
        language="Tagalog",
        package_price=config.DEFAULT_PACKAGE_PRICE,
        status=ProjectStatus.ARCHIVED,
        is_demo=True,
        delivered_at=datetime.utcnow().replace(microsecond=0),
    )
    db.add(archived)
    db.commit()

    status_service.sync_status(db, project)
    status_service.sync_status(db, archived)

    summary = (
        f"Demo project #{project.id} created with a {duration/60:.0f} minute sample video, "
        f"a synthetic transcript ({len(segments)} segments) and {len(DEMO_CANDIDATES)} candidate clips."
    )

    if full:
        summary += " " + _seed_delivery(db, project)

    return summary


def _seed_delivery(db: Session, project: Project) -> str:
    """Real FFmpeg renders + a real ZIP, all from the demo footage."""
    if not config.ffmpeg_info()["available"]:
        return "FFmpeg not available - skipped rendering (re-run with FFmpeg installed for the full demo)."

    chosen = sorted(project.clips, key=lambda c: (c.sort_order, c.start_time))[: config.MAX_SELECTED_CLIPS]
    if len(chosen) < config.MAX_SELECTED_CLIPS:
        return "Not enough demo candidates to render."

    for idx, clip in enumerate(chosen):
        clip.status = ClipStatus.SELECTED
        clip.sort_order = idx
        db.add(clip)
    db.commit()
    status_service.sync_status(db, project)

    failures = 0
    for clip in chosen:
        job = job_service.enqueue(db, project.id, "render_clip", clip_id=clip.id)
        job_service.run_job(job.id)
        db.refresh(clip)
        if clip.status != ClipStatus.RENDERED:
            failures += 1
    if failures:
        return f"{failures} demo render(s) failed - see the Jobs list for the real error."

    for clip in chosen:
        clip.status = ClipStatus.APPROVED
        db.add(clip)
    db.commit()
    db.expire_all()
    status_service.sync_status(db, project)

    job = job_service.enqueue(db, project.id, "package")
    job_service.run_job(job.id)
    db.expire_all()
    db.refresh(project)

    return (
        f"Rendered and approved {len(chosen)} demo clips with FFmpeg and built a real delivery ZIP "
        f"(project status: {project.status})."
    )
