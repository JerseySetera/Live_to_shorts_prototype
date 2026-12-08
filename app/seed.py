"""Deliberate demo data for the live-selling clip studio.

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
    Product,
    Project,
    ProjectStatus,
    Transcript,
)
from app.services import chat_service, job_service, status_service, subtitle_service, video_service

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

# Live-selling products shown during the demo stream.
DEMO_PRODUCTS = [
    {
        "name": "Limited Edition Graphic Tee",
        "aliases": "tee, t-shirt, shirt, graphic tee",
        "price_text": "₱899",
        "notes": "100% cotton, front and back print, sizes S-2XL. Limited run for this live.",
        "start_time": 0.0,
        "end_time": 200.0,
        "sort_order": 1,
    },
    {
        "name": "Two-Piece Tee Bundle",
        "aliases": "bundle, two pieces, pair",
        "price_text": "₱1,599",
        "notes": "Any two tees today for ₱1,599. Best value on the stream.",
        "start_time": 130.0,
        "end_time": 240.0,
        "sort_order": 2,
    },
]

# (start, duration, category, title, hook, caption, cta, score, price, offer, hashtags, product_index)
DEMO_CANDIDATES = [
    (4, 28, "Product demonstration", "Fabric close-up: what this tee is made of",
     "Look at this fabric up close 👀", "100% cotton, thick but breathable for our weather.",
     "Comment your size and we'll check stock.", 84, "₱899", "Live price today only",
     "#LiveSelling #ShopeeLive #TikTokMadeMeBuyIt", 0),
    (34, 26, "Objection handling", "Does it shrink after washing?",
     "Will this shrink? Here's the truth", "Wash inside out, cold water — minimal shrink.",
     "Save this before your next laundry day.", 78, "", "", "#LaundryTips #LiveSale", 0),
    (58, 28, "Comparison", "Old vs new: what actually changed",
     "Old version vs new version", "Heavier fabric, front and back print on the new drop.",
     "Tap the cart for the new drop.", 81, "₱899", "New drop", "#OOTD #LiveSelling", 0),
    (88, 22, "Product demonstration", "Color fastness rub test",
     "Does the color transfer? Let's test it", "Rubbed on white cloth — no transfer.",
     "Order now, limited run only.", 76, "₱899", "", "#QualityCheck #ShopeeLive", 0),
    (110, 24, "Social proof", "Best seller from the last drop",
     "This colorway sold out last time", "Our best seller — restocked for this live only.",
     "Grab it before it sells out again.", 83, "₱899", "Restocked today", "#BestSeller #TikTokShop", 0),
    (134, 26, "Try-on / sizing", "Ribbed neckline and regular fit",
     "The neck won't stretch out", "Ribbed collar + pre-shrunk fabric, regular fit.",
     "Add to cart before we sell out.", 79, "₱899", "Sizes S–2XL", "#SizeCheck #LiveSale", 0),
    (160, 26, "Bundle deal", "Bundle deal mentioned on stream",
     "Two pieces = better price 🔥", "Two tees for ₱1,599 today only.",
     "Grab the two-piece bundle.", 88, "₱1,599", "2 for ₱1,599", "#BundleDeal #ShopeeLive", 1),
    (186, 28, "Unboxing", "Unboxing: how it arrives",
     "This is exactly how it ships 📦", "Recyclable poly bag + artist card inside.",
     "Order today, ships within 24 hours.", 77, "₱899", "Ships in 24h", "#Unboxing #LiveSelling", 0),
    (20, 24, "Price drop", "Price reveal on the stream",
     "Today's live price is…", "₱899 for the limited edition tee, down from ₱1,199.",
     "Tap the cart to lock the price.", 86, "₱899", "Was ₱1,199", "#PriceDrop #TikTokShop", 0),
    (70, 26, "Objection handling", "Is it unisex and gym-ready?",
     "Unisex? Gym-ready? Yes ✅", "Regular fit, breathable cotton for any activity.",
     "Drop your questions below.", 74, "", "", "#FAQ #LiveSale", 0),
    (100, 22, "Scarcity / urgency", "Only a limited number for this live",
     "We don't restock this week ⏳", "Limited production run for this live session.",
     "Check out now before your size is gone.", 87, "₱899", "Limited stock", "#LimitedDrop #ShopeeLive", 0),
    (150, 22, "Call to action", "Checkout reminder before the next item",
     "If it's in your cart, check out now", "We move to the next item in a minute.",
     "Message us directly to claim.", 72, "₱899", "", "#LiveShopping #TikTokLive", 0),
    (178, 24, "Testimonial", "Local artist collaboration print",
     "A local artist designed this 🎨", "Small batch printing, consistent quality.",
     "Support local — tap to order.", 75, "₱899", "Artist collab", "#SupportLocal #OOTD", 0),
    (196, 26, "Giveaway", "Store pickup + giveaway tease",
     "Prefer pickup? We've got you", "Makati branch accepts pickups; giveaway at 500 viewers.",
     "Message the page to reserve.", 73, "", "Giveaway at 500 viewers", "#Giveaway #LiveSale", 0),
]

DEMO_CHAT = [
    (6, "maria", "ang ganda! 😍"),
    (21, "jun", "magkano po?"),
    (23, "ella", "size M available?"),
    (26, "maria", "mine! order na"),
    (38, "kiko", "will it shrink?"),
    (41, "jun", "cold wash lang ba?"),
    (60, "ella", "compare sa old tee please"),
    (72, "maria", "unisex po ba?"),
    (90, "kiko", "wow no transfer 🔥"),
    (101, "jun", "sold out na ba size L?"),
    (112, "ella", "best seller talaga"),
    (136, "maria", "size chart po"),
    (152, "kiko", "checkout ko na"),
    (162, "jun", "bundle po dalawa"),
    (164, "ella", "mine dalawa"),
    (188, "maria", "ang bilis ng shipping"),
    (198, "kiko", "may giveaway?"),
    (202, "jun", "ready na ako"),
    (210, "ella", "sulit!"),
    (220, "maria", "order na kayo"),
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


def _write_demo_chat(project: Project) -> tuple[Path, int]:
    folder = config.CHAT_DIR / f"project_{project.id}"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "demo_chat.csv"
    lines = ["timestamp,user,message"]
    for seconds, user, message in DEMO_CHAT:
        lines.append(f"{seconds},{user},{message}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    messages = chat_service.parse_chat(
        path.read_text(encoding="utf-8"), filename=path.name, duration=float(project.source_duration or 0)
    )
    return path, len(messages)


def seed_demo(db: Session, full: bool = False) -> str:
    existing = db.query(Project).filter(Project.is_demo.is_(True)).first()
    if existing is not None:
        return f"Demo data already present (project #{existing.id} '{existing.project_name}'). Nothing changed."

    from app.services import file_service  # noqa: F401 - kept local to avoid a cycle at import time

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
            "(Sample data for the Live Clip Studio prototype - not a real listing.)"
        ),
        language="Taglish",
        platform="TikTok Live",
        layout_default="crop",
        target_clip_count=10,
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

    # ------------------------------------------------------------- products
    products: list[Product] = []
    for data in DEMO_PRODUCTS:
        product = Product(project_id=project.id, **data)
        db.add(product)
        products.append(product)
    db.commit()
    for product in products:
        db.refresh(product)

    # ----------------------------------------------------------- chat replay
    chat_path, chat_count = _write_demo_chat(project)
    project.chat_path = str(chat_path)
    project.chat_count = chat_count
    db.add(project)

    # ------------------------------------------------- hand written candidates
    for order, item in enumerate(DEMO_CANDIDATES, start=1):
        start, dur, category, title, hook, caption, cta, score, price, offer, hashtags, product_idx = item
        end = min(start + dur, duration)
        product = products[product_idx] if product_idx < len(products) else None
        badge = " · ".join(part for part in (price, offer) if part)
        chat_evidence = chat_service.evidence_for_range(
            [{"t": float(t), "user": u, "text": m} for t, u, m in DEMO_CHAT], start, end
        )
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
                hashtags=hashtags,
                transcript_evidence=_evidence(segments, start, end),
                explanation="Hand-written live-selling sample shipped with the demo data.",
                status=ClipStatus.CANDIDATE,
                origin="demo",
                crop_position="center",
                layout="crop",
                subtitle_enabled=True,
                score=float(score),
                product_id=product.id if product else None,
                product_name=product.name if product else "",
                price_text=price,
                offer_text=offer,
                badge_text=badge,
                chat_evidence=chat_evidence,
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
        platform="Facebook Live",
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
        platform="Shopee Live",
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
        f"a synthetic transcript ({len(segments)} segments), {len(products)} products, "
        f"{chat_count} chat messages and {len(DEMO_CANDIDATES)} scored candidates."
    )

    if full:
        summary += " " + _seed_delivery(db, project)

    return summary


def _seed_delivery(db: Session, project: Project) -> str:
    """Real FFmpeg renders + a real ZIP, all from the demo footage."""
    if not config.ffmpeg_info()["available"]:
        return "FFmpeg not available - skipped rendering (re-run with FFmpeg installed for the full demo)."

    target_count = config.clip_target(project.target_clip_count, project.source_duration)
    chosen = sorted(project.clips, key=lambda c: (-c.score, c.sort_order, c.start_time))[:target_count]
    if len(chosen) < config.MIN_DELIVERY_CLIPS:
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
