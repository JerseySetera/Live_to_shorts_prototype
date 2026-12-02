"""Smoke tests: every rewritten template renders with real data."""

from __future__ import annotations

import json

from app.models import Clip, ClipStatus, Product, ProjectStatus


def _ok(client, path):
    resp = client.get(path)
    assert resp.status_code == 200, f"{path} -> {resp.status_code}"
    assert "text/html" in resp.headers.get("content-type", "")
    return resp.text


def _seed_rich_project(db, project):
    project.status = ProjectStatus.NEEDS_CLIP_SELECTION
    project.layout_default = "crop"
    project.platform = "TikTok Live"
    project.analysis_json = json.dumps(
        {
            "generated_at": "2026-11-28T10:00:00Z",
            "candidate_count": 2,
            "layout": "crop",
            "chat": {"count": 4, "unique_users": 3},
            "signals": {"audio": False, "visual": False, "scene_cuts": 0, "seconds": 0},
            "warnings": [],
        }
    )
    db.add(Product(
        project_id=project.id,
        name="Cotton Tee",
        aliases="cotton t-shirt, tee",
        price_text="₱299",
        start_time=15,
        end_time=60,
    ))
    for index, status in enumerate(
        [ClipStatus.CANDIDATE, ClipStatus.SELECTED, ClipStatus.RENDERED, ClipStatus.APPROVED]
    ):
        db.add(Clip(
            project_id=project.id,
            start_time=index * 20,
            end_time=index * 20 + 30,
            status=status,
            origin="analysis" if index % 2 else "manual",
            title=f"Live moment {index}",
            category="Price drop",
            hook="The price just dropped",
            caption="Cotton Tee · ₱299. Comment MINE.",
            cta="Comment MINE",
            hashtags="#LiveSelling #CottonTee",
            score=78.5,
            score_breakdown_json=json.dumps({"peak": 0.8, "cues": 0.7, "product": True}),
            price_text="₱299",
            offer_text="Buy 1 Take 1",
            badge_text="₱299 · Buy 1 Take 1",
            layout="crop",
            chat_evidence="ana: mine po",
        ))
    db.commit()
    db.refresh(project)


def test_empty_pages_render(client, fresh_db):
    assert "Turn a livestream into sales clips" in _ok(client, "/")  # empty home invites a first project
    assert "All projects" in _ok(client, "/projects")
    assert "New project" in _ok(client, "/projects/new")
    assert client.get("/clips", follow_redirects=False).headers["location"] == "/"
    assert "Deliveries" in _ok(client, "/deliveries")
    assert "Settings" in _ok(client, "/settings")
    assert "Insights" in _ok(client, "/analytics")


def test_project_pages_render(client, fresh_db, project):
    _seed_rich_project(fresh_db, project)

    detail = _ok(client, f"/projects/{project.id}")
    assert project.project_name in detail
    assert "Cotton Tee" in detail

    clips = _ok(client, f"/projects/{project.id}/clips")
    assert "Live moment 0" in clips
    assert "Comment MINE" in clips

    assert "Upload" in _ok(client, f"/projects/{project.id}/upload")
    assert project.project_name in _ok(client, f"/projects/{project.id}/upload")


def test_settings_page_exposes_new_detection_fields(client, fresh_db):
    page = _ok(client, "/settings")
    for label in ("minimum score", "framing", "caption", "chat", "local ai"):
        assert label in page.lower()


def test_dashboard_and_deliveries_reflect_min_one_rule(client, fresh_db, project):
    _seed_rich_project(fresh_db, project)
    dashboard = _ok(client, "/")
    assert project.project_name in dashboard

    deliveries = _ok(client, "/deliveries")
    assert "clip" in deliveries.lower()


def test_clip_queue_lists_projects_with_media(client, fresh_db, project, transcript):
    page = _ok(client, "/clips")
    assert project.project_name in page


def test_unknown_project_redirects_with_flash(client):
    resp = client.get("/projects/9999", follow_redirects=False)
    assert resp.status_code == 303
    assert "err=" in resp.headers["location"]
