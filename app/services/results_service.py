"""Clip results: what each posted clip earned, and which kinds of clips sell.

Only figures the seller typed in are used; nothing is estimated.
"""

from __future__ import annotations

from collections import defaultdict

from sqlalchemy.orm import Session

from app.models import Clip, ClipResult, Project
from app.services import platform_service


def results_by_clip(project: Project) -> dict[int, dict[str, ClipResult]]:
    out: dict[int, dict[str, ClipResult]] = {}
    for clip in project.clips:
        for result in clip.results:
            out.setdefault(clip.id, {})[result.platform] = result
    return out


def project_totals(project: Project) -> dict:
    rows = [r for c in project.clips for r in c.results]
    views = sum(r.views for r in rows)
    orders = sum(r.orders for r in rows)
    sales = sum(r.sales for r in rows)
    cost = float(project.package_price or 0.0)
    by_platform: dict[str, dict] = {}
    for r in rows:
        p = by_platform.setdefault(r.platform, {"views": 0, "orders": 0, "sales": 0.0, "clips": 0})
        p["views"] += r.views
        p["orders"] += r.orders
        p["sales"] += r.sales
        p["clips"] += 1
    return {
        "clips": len({r.clip_id for r in rows}),
        "views": views,
        "orders": orders,
        "sales": sales,
        "cost": cost,
        "return_per_peso": round(sales / cost, 1) if cost and sales else None,
        "orders_per_1k": round(orders / views * 1000, 1) if views else None,
        "by_platform": {platform_service.PACKS[k].label if k in platform_service.PACKS else k: v
                        for k, v in by_platform.items()},
    }


def save(db: Session, clip: Clip, platform: str, views: int, orders: int, sales: float, posted_on=None) -> ClipResult:
    result = next((r for r in clip.results if r.platform == platform), None)
    if result is None:
        result = ClipResult(clip_id=clip.id, platform=platform)
        clip.results.append(result)
    result.views = max(0, int(views))
    result.orders = max(0, int(orders))
    result.sales = max(0.0, float(sales))
    result.posted_on = posted_on
    db.add(result)
    db.commit()
    return result


def what_sells(db: Session, min_clips: int = 1) -> dict:
    """Across every project: which moment types, platforms and lengths bring orders."""
    rows = db.query(ClipResult, Clip).join(Clip, Clip.id == ClipResult.clip_id).all()

    def bucket() -> dict:
        return {"clips": 0, "views": 0, "orders": 0, "sales": 0.0}

    groups: dict[str, dict[str, dict]] = {"category": defaultdict(bucket), "platform": defaultdict(bucket),
                                           "length": defaultdict(bucket)}
    for result, clip in rows:
        seconds = clip.rendered_duration or clip.duration
        length = "under 20 s" if seconds < 20 else "20-40 s" if seconds < 40 else "40 s or longer"
        platform = platform_service.PACKS[result.platform].label if result.platform in platform_service.PACKS \
            else result.platform
        for name, key in (("category", clip.category or "Other"), ("platform", platform), ("length", length)):
            g = groups[name][key]
            g["clips"] += 1
            g["views"] += result.views
            g["orders"] += result.orders
            g["sales"] += result.sales

    def table(name: str) -> list[dict]:
        out = []
        for key, g in groups[name].items():
            if g["clips"] < min_clips:
                continue
            out.append({"name": key, **g, "orders_per_clip": round(g["orders"] / g["clips"], 1),
                        "sales_per_clip": g["sales"] / g["clips"],
                        "orders_per_1k": round(g["orders"] / g["views"] * 1000, 1) if g["views"] else None})
        return sorted(out, key=lambda r: -r["sales_per_clip"])

    return {
        "tracked": len(rows),
        "orders": sum(r.orders for r, _ in rows),
        "sales": sum(r.sales for r, _ in rows),
        "category": table("category"),
        "platform": table("platform"),
        "length": table("length"),
    }
