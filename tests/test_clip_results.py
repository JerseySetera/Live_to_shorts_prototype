"""Phase 5: clip results tracker (views, orders, sales, return per peso)."""

from __future__ import annotations

from app.models import Clip, ClipResult, ClipStatus
from app.services import results_service


def _clips(db, project):
    a = Clip(project_id=project.id, start_time=0, end_time=15, title="Price drop Court", category="Price drop",
             status=ClipStatus.APPROVED, sort_order=0)
    b = Clip(project_id=project.id, start_time=60, end_time=110, title="Sizing talk", category="Try-on / sizing",
             status=ClipStatus.APPROVED, sort_order=1)
    db.add_all([a, b])
    db.commit()
    db.refresh(project)
    return a, b


def test_save_page_and_totals(client, fresh_db, project):
    project.package_price = 1000
    a, b = _clips(fresh_db, project)
    page = client.get(f"/projects/{project.id}/results?platform=tiktok").text
    assert "Price drop Court" in page and "Save TikTok Shop results" in page
    client.post(f"/projects/{project.id}/results", data={
        "platform": "tiktok", f"c{a.id}_views": "12.5k", f"c{a.id}_orders": "9", f"c{a.id}_sales": "₱1,710",
        f"c{a.id}_posted": "2026-12-03", f"c{b.id}_views": "", f"c{b.id}_orders": "", f"c{b.id}_sales": ""})
    client.post(f"/projects/{project.id}/results", data={
        "platform": "facebook", f"c{b.id}_views": "800", f"c{b.id}_orders": "2", f"c{b.id}_sales": "380"})
    fresh_db.expire_all()
    rows = {(r.clip_id, r.platform): r for r in fresh_db.query(ClipResult).all()}
    assert set(rows) == {(a.id, "tiktok"), (b.id, "facebook")}  # empty rows are not stored
    assert rows[(a.id, "tiktok")].views == 12500 and rows[(a.id, "tiktok")].sales == 1710
    fresh_db.refresh(project)
    totals = results_service.project_totals(project)
    assert totals["sales"] == 2090 and totals["orders"] == 11 and totals["return_per_peso"] == 2.1
    assert set(totals["by_platform"]) == {"TikTok Shop", "Facebook Reels"}
    page = client.get(f"/projects/{project.id}/results?platform=tiktok").text
    assert "₱2,090" in page and 'value="12500"' in page


def test_update_existing_and_what_sells(client, fresh_db, project):
    a, b = _clips(fresh_db, project)
    results_service.save(fresh_db, a, "tiktok", 1000, 3, 570)
    results_service.save(fresh_db, a, "tiktok", 2000, 5, 950)  # updated, not duplicated
    results_service.save(fresh_db, b, "tiktok", 3000, 1, 190)
    assert fresh_db.query(ClipResult).count() == 2
    sells = results_service.what_sells(fresh_db)
    assert sells["tracked"] == 2 and sells["orders"] == 6
    assert sells["category"][0]["name"] == "Price drop"  # best seller first
    assert {r["name"] for r in sells["length"]} == {"under 20 s", "40 s or longer"}
    page = client.get("/analytics").text
    assert "What sells" in page and "Price drop" in page


def test_deleting_a_clip_removes_its_results(client, fresh_db, project):
    a, _ = _clips(fresh_db, project)
    results_service.save(fresh_db, a, "shopee", 10, 1, 100)
    fresh_db.delete(a)
    fresh_db.commit()
    assert fresh_db.query(ClipResult).count() == 0
