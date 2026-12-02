"""Phase 3: platform packs, repeat-clip guard, posting planner, FB/Shopee CTAs."""

from __future__ import annotations

import zipfile
from datetime import date

from app import config
from app.models import Clip, ClipStatus, Product
from app.services import livesell_service, packaging_service
from app.services import platform_service as ps


def _clip(i, *, product_id=None, product="", category="Price drop", start=None, score=8.0, **kw):
    start = i * 100 if start is None else start
    return Clip(id=i, start_time=start, end_time=start + 20, title=f"Clip {i}", hook=f"Hook {i}",
                caption=kw.pop("caption", f"{product or 'Item'} · ₱190. Comment MINE to reserve yours"),
                cta=kw.pop("cta", "Comment MINE to reserve yours"), hashtags="#LiveSelling #TikTok #Court",
                category=category, product_id=product_id, product_name=product, score=score,
                transcript_evidence=kw.pop("text", f"words of clip {i} " * 3), **kw)


def test_pack_key_and_cta_per_platform():
    assert ps.pack_key("Facebook Live") == "facebook" and ps.pack_key("Shopee Live") == "shopee"
    assert ps.pack_key("Lazada Live") == "shopee" and ps.pack_key("TikTok Live") == "tiktok"
    assert ps.adapt_cta("Tap the basket before the price goes back up", "facebook") == ps.PACKS["facebook"].cta
    assert ps.adapt_cta("Comment MINE to reserve yours", "tiktok") == ps.PACKS["tiktok"].cta
    assert ps.adapt_cta("Comment MINE to reserve yours", "facebook") == "Comment MINE to reserve yours"
    assert ps.adapt_cta("Ask your question in the chat", "shopee") == "Ask your question in the chat"


def test_caption_and_hashtags_per_platform():
    clip = _clip(1, product="Court")
    fb = ps.caption_for(clip, "facebook")
    tt = ps.caption_for(clip, "tiktok")
    assert "Comment MINE" in fb and "#LiveSelling" in fb
    assert "Tap the basket" in tt and "Comment MINE" not in tt and tt.splitlines()[-1].startswith("#TikTokShopPH")
    sh = ps.caption_for(clip, "shopee").splitlines()[-1].split()
    assert sh[0] == "#ShopeePH" and len(sh) <= 3 and "#TikTok" not in sh


def test_analysis_ctas_follow_the_project_platform():
    segs = [{"start": 0, "end": 20, "text": "Mine na! 190 pesos lang, last two pieces, comment mine now, checkout!"},
            {"start": 20, "end": 40, "text": "Sobrang ganda ng tela, tingnan niyo, size small to large."}]
    for platform, bad in (("Facebook Live", "basket"), ("TikTok Live", "Comment MINE")):
        cands = livesell_service.find_candidates(segs, 40.0, platform=platform, quality_bar=0)
        assert cands, platform
        assert all(bad.lower() not in c["cta"].lower() for c in cands), (platform, [c["cta"] for c in cands])


def test_repeat_guard_flags_same_product_and_overlap():
    a = _clip(1, product_id=5, product="Court", score=9)
    b = _clip(2, product_id=5, product="Court", score=7)  # same product + same kind of moment
    c = _clip(3, start=105, score=6, category="Giveaway", text="totally different giveaway words here")  # overlaps a
    d = _clip(4, product_id=6, product="Storm", category="Bundle deal", text="bundle of storm two pairs")
    warn = ps.repeat_warnings([a, b, c, d])
    assert warn[2][0] == 1 and "same product" in warn[2][1]
    assert warn[3][0] == 1 and "same part" in warn[3][1]
    assert 1 not in warn and 4 not in warn


def test_schedule_spreads_products_and_respects_per_day():
    clips = [_clip(1, product_id=5, product="Court", score=9), _clip(2, product_id=5, product="Court", score=8),
             _clip(3, product_id=6, product="Storm", score=7, category="Bundle deal", text="storm bundle"),
             _clip(4, product_id=7, product="Base", score=6, category="Giveaway", text="base giveaway")]
    plan = ps.schedule(clips, "facebook", start=date(2026, 12, 3))
    by_day = {}
    for row in plan:
        by_day.setdefault(row["date"], []).append(row["clip"])
    assert len(plan) == 4 and all(len(v) <= 2 for v in by_day.values())
    assert all(len({c.product_id for c in v}) == len(v) for v in by_day.values())  # one product per day
    assert plan[0]["clip"].id == 1 and plan[0]["date"] == date(2026, 12, 3) and plan[0]["time"] == "12:00"
    single = ps.schedule(clips, "tiktok", start=date(2026, 12, 3), per_day=1)
    assert [r["time"] for r in single] == ["19:00"] * 4 and len({r["date"] for r in single}) == 4


# ------------------------------------------------------------- pages / zip ---


def _approved(fresh_db, project, n=3):
    clips = []
    for i in range(n):
        out_dir = config.CLIPS_DIR / f"plat_{project.id}_{i}"
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / "clip.mp4"
        out.write_bytes(b"\x00" * 64)
        clip = Clip(project_id=project.id, start_time=i * 60, end_time=i * 60 + 20, title=f"Deal {i}",
                    hook=f"Hook {i}", caption=f"Court · ₱190. Comment MINE to reserve yours", cta="Comment MINE to reserve yours",
                    hashtags="#LiveSelling", category="Price drop", status=ClipStatus.APPROVED, output_path=str(out),
                    score=9 - i, product_name="Court" if i < 2 else "", transcript_evidence=f"text {i}")
        fresh_db.add(clip)
        clips.append(clip)
    fresh_db.commit()
    fresh_db.refresh(project)
    return clips


def test_posting_plan_page(client, fresh_db, project):
    assert "No approved clips yet" in client.get(f"/projects/{project.id}/plan").text
    _approved(fresh_db, project)
    page = client.get(f"/projects/{project.id}/plan?platform=shopee&per_day=1&start=2026-12-10").text
    assert "Shopee Video checklist" in page and "#ShopeePH" in page and "Thu Dec 10" in page
    assert "Tap the product below to buy" in page and "look-alike" in page  # Deal 0 and 1 share a product
    fb = client.get(f"/projects/{project.id}/plan?platform=facebook").text
    assert "Comment MINE" in fb and "Facebook Reels checklist" in fb


def test_review_shows_repeat_warning(client, fresh_db, project):
    _approved(fresh_db, project)
    page = client.get(f"/projects/{project.id}/clips").text
    assert "Looks like a repeat of" in page


def test_zip_has_platform_folders(fresh_db, project):
    _approved(fresh_db, project)
    delivery = packaging_service.build_package(project)
    with zipfile.ZipFile(delivery.zip_path) as zf:
        names = set(zf.namelist())
        for key in ("tiktok", "shopee", "facebook"):
            assert f"platforms/{key}/posting_plan.csv" in names and f"platforms/{key}/CHECKLIST.txt" in names
        tiktok = zf.read("platforms/tiktok/posting_plan.csv").decode("utf-8-sig")
        assert tiktok.startswith("day,time,file") and "Tap the basket" in tiktok and "videos/01_" in tiktok
        assert "[ ] No other app's watermark" in zf.read("platforms/shopee/CHECKLIST.txt").decode()
