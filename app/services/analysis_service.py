"""Live-selling analysis orchestration.

This is the Clips Kitty step adapted to a live sale: read the transcript, the
room (audio + visual), the chat replay and the product catalog, then fuse them
into scored, sentence-aligned clip candidates.

No cloud service and no language model is required for the detection itself.
The optional local Ollama pass only rewrites titles/captions after the
timestamps are already decided - it can never invent a moment.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Callable

from sqlalchemy.orm import Session

from app import config
from app.models import Clip, ClipStatus, Project
from app.services import (
    brand_service,
    chat_service,
    file_service,
    highlight_service,
    livesell_service,
    signal_service,
    subtitle_service,
    video_service,
)

logger = logging.getLogger("lts.analysis")

COPY_SYSTEM = (
    "You write short-form selling copy for a live-selling clip. Use ONLY the "
    "transcript and product name provided. Never invent a price, discount, "
    "promise, testimonial or product claim. Return STRICT JSON only."
)


class AnalysisError(RuntimeError):
    """A human-readable reason the analysis could not run."""


def _analysis_path(project_id: int) -> Path:
    return config.ANALYSIS_DIR / f"project_{project_id}.json"


def _read_chat_messages(project: Project) -> list[dict]:
    """Load and parse the imported chat replay, if any."""
    path = str(project.chat_path or "").strip()
    if not path or not Path(path).exists():
        return []
    try:
        content = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return chat_service.parse_chat(
        content,
        filename=Path(path).name,
        duration=float(project.source_duration or 0.0),
    )


def _resolve_layout(project: Project, settings: dict) -> str:
    """Honour the project layout, but keep a portrait livestream portrait."""
    layout = str(project.layout_default or settings.get("default_layout") or "crop").lower()
    if layout not in config.CLIP_LAYOUTS:
        layout = "crop"
    if layout == "crop" and project.source_video_path:
        try:
            info = video_service.probe(project.source_video_path)
            if info.width and info.height and info.height > info.width * 1.15:
                layout = "vertical"
        except video_service.VideoError:
            pass
    return layout


def proxy_target(project: Project) -> Path | None:
    """Where to write the review proxy, or None when a current one exists."""
    if file_service.proxy_is_current(project.id, project.source_video_path):
        return None
    return file_service.proxy_path(project.id)


def _run_signals(
    project: Project,
    settings: dict,
    duration: float,
    progress: Callable[[float], None] | None,
    warnings: list[str],
) -> dict:
    """Audio/visual signals. Text-only analysis still works when this fails."""
    source = str(project.source_video_path or "").strip()
    want_audio = bool(settings.get("analysis_audio", True))
    want_visual = bool(settings.get("analysis_visual", True))
    if not source or not Path(source).exists() or not (want_audio or want_visual):
        return {}
    if not config.ffmpeg_info()["available"]:
        warnings.append("FFmpeg was not found, so audio/visual signals were skipped.")
        return {}
    try:
        return signal_service.analyze_signals(
            source,
            duration,
            audio=want_audio,
            visual=want_visual,
            progress_cb=(lambda p: progress(0.15 + 0.55 * p)) if progress else None,
            proxy_path=proxy_target(project),
        )
    except Exception as exc:  # noqa: BLE001 - analysis must degrade, not die
        logger.warning("Signal analysis failed for project %s: %s", project.id, exc)
        warnings.append(f"Audio/visual analysis failed: {exc}")
        return {}


# ------------------------------------------------------------- learning ----
# Like Clips Kitty's creator learning: the operator's own decisions nudge the
# score of each moment *type*. Bounded (+/-6 points), additive, and inert until
# there are enough decisions to mean something.
LEARN_MIN_DECISIONS = 10
LEARN_MAX_POINTS = 6.0
_KEPT = (ClipStatus.SELECTED, ClipStatus.RENDERED, ClipStatus.APPROVED)


def learned_category_bias(db: Session) -> tuple[dict[str, float], int]:
    """Per-category score nudge from past selections/approvals/rejections.

    Kept (selected, rendered, approved) counts +1; rejected counts -1; a
    machine suggestion left unpicked in a project where the operator did pick
    clips counts as a weak "no" (0.3).
    """
    rows = (
        db.query(Clip.category, Clip.status, Clip.project_id)
        .filter(Clip.origin == "analysis")
        .all()
    )
    chose = {pid for _, status, pid in rows if status in _KEPT or status == ClipStatus.REJECTED}
    stats: dict[str, list[float]] = {}
    explicit = 0
    for category, status, pid in rows:
        if status in _KEPT:
            yes, no = 1.0, 0.0
            explicit += 1
        elif status == ClipStatus.REJECTED:
            yes, no = 0.0, 1.0
            explicit += 1
        elif status == ClipStatus.CANDIDATE and pid in chose:
            yes, no = 0.0, 0.3
        else:
            continue
        entry = stats.setdefault(category or "", [0.0, 0.0])
        entry[0] += yes
        entry[1] += no
    if explicit < LEARN_MIN_DECISIONS:
        return {}, 0
    total_yes = sum(v[0] for v in stats.values())
    total = sum(v[0] + v[1] for v in stats.values())
    overall = (total_yes + 1.0) / (total + 2.0)
    prior = 5.0  # pseudo-decisions: a category needs evidence to move
    bias = {}
    for category, (yes, no) in stats.items():
        rate = (yes + overall * prior) / (yes + no + prior)
        value = max(-LEARN_MAX_POINTS, min(LEARN_MAX_POINTS, 25.0 * (rate - overall)))
        if abs(value) >= 0.5:
            bias[category] = round(value, 1)
    return bias, explicit


# --------------------------------------------------------------- rerank ----
RERANK_POOL = 8
RERANK_MAX_BONUS = 6.0
RERANK_SYSTEM = (
    "You rank live-selling clips for TikTok/Reels. Judge each by: a hook in the "
    "first seconds, a clear product, the price or deal said out loud, urgency, "
    "and whether the seller's energy backs the words. Buyer roll-call and dead "
    "air are weak. Return STRICT JSON only."
)


def _rerank_prompt(pool: list[dict]) -> str:
    lines = [
        "Order these clip candidates from MOST to LEAST likely to sell on a short-video feed.",
        "",
    ]
    for index, item in enumerate(pool):
        start = float(item.get("start_time", 0))
        breakdown = item.get("score_breakdown") or {}
        lines.append(
            f"[{index}] {int(start // 60):02d}:{int(start % 60):02d} "
            f"{item.get('category')} | price {item.get('price_text') or '-'} | "
            f"offer {item.get('offer_text') or '-'} | audio {int(100 * breakdown.get('audio', 0))}% | "
            f"visual {int(100 * breakdown.get('visual', 0))}%\n"
            f"    \"{str(item.get('transcript_evidence') or '')[:280]}\""
        )
    lines += ["", 'Return JSON: {"order": [indices, best first, each index exactly once]}']
    return "\n".join(lines)


def _apply_rerank(candidates: list[dict], order: list) -> bool:
    """Add a never-negative bonus by LLM rank; returns False on bad output."""
    n = min(RERANK_POOL, len(candidates))
    if n < 2:
        return False
    seen: list[int] = []
    for value in order or []:
        try:
            index = int(value)
        except (TypeError, ValueError):
            continue
        if 0 <= index < n and index not in seen:
            seen.append(index)
    if len(seen) < n // 2:
        return False
    seen += [i for i in range(n) if i not in seen]
    for rank, index in enumerate(seen):
        bonus = round((n - 1 - rank) / max(n - 1, 1) * RERANK_MAX_BONUS, 1)
        item = candidates[index]
        item["score"] = round(min(100.0, float(item["score"]) + bonus), 1)
        item.setdefault("score_breakdown", {})["llm_rerank"] = bonus
    candidates.sort(key=lambda item: -float(item["score"]))
    for position, item in enumerate(candidates, start=1):
        item["sort_order"] = position
    return True


def _rerank_with_llm(candidates: list[dict], settings: dict, warnings: list[str]) -> None:
    """Clips Kitty-style head-to-head rerank of the finalists (optional).

    Small local models score everything in a narrow band; comparing the top
    few side by side is more reliable. It only adds 0-6 points by rank, so a
    bad answer can reorder the finalists but never sink a good clip.
    """
    if len(candidates) < 2 or not settings.get("llm_rerank", True):
        return
    try:
        info = config.ollama_check()
    except Exception:  # noqa: BLE001
        return
    if not info.get("available"):
        return
    model = str(settings.get("ollama_model") or "llama3.2")
    if not info.get("model_ready") and info.get("models"):
        model = info["models"][0]
    pool = candidates[:RERANK_POOL]
    try:
        data = highlight_service._call_ollama(_rerank_prompt(pool), model, RERANK_SYSTEM)
    except Exception as exc:  # noqa: BLE001 - deterministic order stays
        warnings.append(f"Local rerank skipped: {exc}")
        return
    order = data.get("order") if isinstance(data, dict) else None
    if not _apply_rerank(candidates, order):
        warnings.append("Local rerank returned an unusable order - kept the signal ranking.")


def _enrich_copy(
    candidates: list[dict],
    project: Project,
    settings: dict,
    warnings: list[str],
    progress: Callable[[float], None] | None = None,
) -> None:
    """Optional local-LLM rewrite of titles/captions. Timestamps are untouched."""
    if not candidates or not settings.get("llm_copy_enabled", True):
        return
    try:
        info = config.ollama_check()
    except Exception:  # noqa: BLE001 - the optional pass must never block detection
        return
    if not info.get("available"):
        return

    model = str(settings.get("ollama_model") or "llama3.2")
    if not info.get("model_ready") and info.get("models"):
        model = info["models"][0]

    # Local CPU inference is slow: enrich the best few, not all forty.
    for index, candidate in enumerate(candidates[:5]):
        if progress:
            # Heartbeat between slow local LLM calls (stall detection).
            progress(0.86 + 0.015 * index)
        try:
            prompt = livesell_service.copy_prompt(
                candidate,
                str(candidate.get("product_name") or ""),
                project.language,
            )
            data = highlight_service._call_ollama(prompt, model, COPY_SYSTEM)
        except Exception as exc:  # noqa: BLE001 - keep the deterministic copy
            warnings.append(f"Local copy pass skipped: {exc}")
            return
        if not isinstance(data, dict):
            continue
        for key, limit in (("title", 255), ("hook", 400), ("caption", 800),
                           ("cta", 300), ("hashtags", 400)):
            value = str(data.get(key) or "").strip()
            if value:
                candidate[key] = value[:limit]
        if not str(candidate.get("cta") or "").strip():
            candidate["cta"] = candidate.get("cta") or ""


def _replace_candidates(db: Session, project: Project, candidates: list[dict], messages: list[dict]) -> int:
    """Swap old machine suggestions for the new set, keeping human work."""
    # Bulk delete + expire: deleting loaded children through the relationship
    # leaves stale objects in the identity map (same pitfall as transcript
    # replacement).
    db.query(Clip).filter(
        Clip.project_id == project.id,
        Clip.origin == "analysis",
        Clip.status == ClipStatus.CANDIDATE,
    ).delete(synchronize_session="fetch")
    db.expire(project, ["clips"])

    created = 0
    for order, item in enumerate(candidates, start=1):
        start = float(item.get("start_time", 0.0))
        end = float(item.get("end_time", 0.0))
        clip = Clip(
            project_id=project.id,
            start_time=round(start, 3),
            end_time=round(end, 3),
            category=str(item.get("category") or config.CLIP_CATEGORIES[0]),
            title=str(item.get("title") or "")[:255],
            hook=str(item.get("hook") or ""),
            caption=str(item.get("caption") or ""),
            cta=str(item.get("cta") or ""),
            hashtags=str(item.get("hashtags") or ""),
            transcript_evidence=str(item.get("transcript_evidence") or "")[:1200],
            explanation=str(item.get("explanation") or ""),
            score=float(item.get("score") or 0.0),
            score_breakdown_json=json.dumps(item.get("score_breakdown") or {}, ensure_ascii=False),
            signal_json=json.dumps(item.get("score_breakdown") or {}, ensure_ascii=False),
            product_id=item.get("product_id"),
            product_name=str(item.get("product_name") or "")[:160],
            price_text=str(item.get("price_text") or "")[:80],
            offer_text=str(item.get("offer_text") or "")[:160],
            badge_text=str(item.get("badge_text") or "")[:120],
            chat_evidence=chat_service.evidence_for_range(messages, start, end),
            layout=str(item.get("layout") or project.layout_default or "crop"),
            crop_position="center",
            subtitle_enabled=True,
            status=ClipStatus.CANDIDATE,
            origin="analysis",
            sort_order=int(item.get("sort_order") or order),
        )
        db.add(clip)
        created += 1
    db.commit()
    return created


def _summary(project: Project, candidates: list[dict], chat: dict, signals: dict,
             layout: str, warnings: list[str]) -> dict:
    return {
        "generated_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "candidate_count": len(candidates),
        "layout": layout,
        "chat": chat,
        "signals": {
            "audio": bool((signals.get("audio") or {}).get("available")),
            "visual": bool((signals.get("visual") or {}).get("available")),
            "scene_cuts": len((signals.get("visual") or {}).get("scene_cuts") or []),
            "seconds": len(signals.get("combined") or []),
        },
        "warnings": warnings[:6],
    }


def analyze_project(
    db: Session,
    project: Project,
    *,
    progress_cb: Callable[[float], None] | None = None,
    payload: dict | None = None,
) -> dict:
    """Run the full local analysis and persist its result."""
    settings = config.load_settings()
    payload = payload or {}
    transcript = project.transcript
    if transcript is None:
        raise AnalysisError("Transcribe the recording first (or paste/import a transcript).")
    segments = subtitle_service.load_json_segments(transcript.segments_json)
    if not segments:
        raise AnalysisError("The stored transcript has no timestamped segments.")
    # Titles, hooks and evidence use the corrected product names.
    segments = brand_service.fix_segments(segments, project)

    duration = float(project.source_duration or 0.0) or max(
        (float(s.get("end", 0.0)) for s in segments), default=0.0
    )
    if progress_cb:
        progress_cb(0.08)
    warnings: list[str] = []

    # ------------------------------------------------------------- chat ----
    messages = _read_chat_messages(project) if settings.get("analysis_chat", True) else []
    chat = chat_service.score_timeline(messages, duration) if messages else chat_service.score_timeline([], duration)
    chat_summary = chat_service.summarize(messages)
    if progress_cb:
        progress_cb(0.15)

    # ---------------------------------------------------------- signals ----
    signals = _run_signals(project, settings, duration, progress_cb, warnings)
    if (signals.get("visual") or {}).get("proxy"):
        file_service.mark_proxy_current(project.id, project.source_video_path)
    if progress_cb:
        progress_cb(0.74)

    # --------------------------------------------------------- products ----
    products = list(project.products)
    layout = _resolve_layout(project, settings)

    # -------------------------------------------------------- candidates ---
    bias, decisions = learned_category_bias(db)
    candidates = livesell_service.find_candidates(
        segments=segments,
        duration=duration,
        signals=signals,
        chat=chat,
        products=products,
        platform=project.platform or "TikTok Live",
        language=project.language or "English",
        layout=layout,
        max_candidates=int(payload.get("max_candidates") or 0) or None,
        quality_bar=payload.get("quality_bar"),
        category_bias=bias,
    )
    if progress_cb:
        progress_cb(0.86)
    if decisions:
        warnings.append(
            f"Scoring adjusted to your taste from {decisions} past keep/reject decisions."
        )

    if candidates and bool(payload.get("use_llm", True)):
        _rerank_with_llm(candidates, settings, warnings)

    if candidates and bool(payload.get("use_llm", True)):
        _enrich_copy(candidates, project, settings, warnings, progress_cb)

    # ------------------------------------------------------------ persist --
    analysis = {
        "version": 2,
        "project_id": project.id,
        "duration": round(duration, 3),
        "platform": project.platform,
        "layout": layout,
        "generated_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "settings": {
            "clip_min_seconds": settings.get("clip_min_seconds"),
            "clip_max_seconds": settings.get("clip_max_seconds"),
            "quality_bar": settings.get("quality_bar"),
        },
        "chat": chat_summary,
        "signals": signals,
        "products": [
            {"id": p.id, "name": p.name, "price_text": p.price_text}
            for p in products
        ],
        "warnings": warnings,
        "candidates": candidates,
    }
    path = _analysis_path(project.id)
    file_service.write_text(path, json.dumps(analysis, ensure_ascii=False, indent=2))

    project.analysis_path = str(path)
    project.analysis_json = json.dumps(
        _summary(project, candidates, chat_summary, signals, layout, warnings),
        ensure_ascii=False,
    )
    project.analysis_updated_at = datetime.utcnow()
    db.add(project)
    db.commit()
    if progress_cb:
        progress_cb(0.94)

    if not candidates:
        raise AnalysisError(
            f"No moments cleared the quality bar ({int(config.quality_bar())}). "
            "Lower it in Settings or add clips manually."
        )

    created = _replace_candidates(db, project, candidates, messages)
    if progress_cb:
        progress_cb(1.0)
    logger.info(
        "Project %s: %d candidate(s) from %d segment(s), chat=%d, signals=%s",
        project.id, created, len(segments), len(messages),
        "on" if signals else "off",
    )
    return {
        "candidate_count": created,
        "chat": chat_summary,
        "warnings": warnings,
        "analysis_path": str(path),
    }


def summary(project: Project) -> dict:
    """Compact, template-friendly view of the last analysis."""
    try:
        data = json.loads(project.analysis_json or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}
