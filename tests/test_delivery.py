"""Delivery packaging: ZIP creation, contents and approval gating."""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

import pytest

from app import config
from app.models import Clip, ClipStatus, Delivery, ProjectStatus
from app.services import packaging_service


def _make_clips(fresh_db, project, count, status=ClipStatus.APPROVED, tmp=None, rejected=0):
    clips = []
    for i in range(count):
        out_dir = config.CLIPS_DIR / f"test_{project.id}_{i}"
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / "clip.mp4"
        out.write_bytes(b"\x00\x00\x00\x18ftypmp42" + bytes([i]) * 512)
        clip = Clip(
            project_id=project.id,
            start_time=i * 10,
            end_time=i * 10 + 20,
            title=f"Clip number {i + 1}",
            hook=f"Hook {i}",
            caption=f"Caption {i}",
            cta=f"CTA {i}",
            category="Product benefit",
            status=status,
            output_path=str(out),
            sort_order=i,
        )
        fresh_db.add(clip)
        clips.append(clip)
    for i in range(rejected):
        clip = Clip(project_id=project.id, start_time=100 + i, end_time=120 + i,
                    title=f"Rejected {i}", status=ClipStatus.REJECTED, sort_order=99 + i)
        fresh_db.add(clip)
        clips.append(clip)
    fresh_db.commit()
    return clips


def test_delivery_requires_at_least_one_approved(fresh_db, project):
    _make_clips(fresh_db, project, 0, rejected=3)
    fresh_db.refresh(project)
    with pytest.raises(packaging_service.DeliveryError, match="1 approved clip"):
        packaging_service.build_package(project)


def test_delivery_accepts_a_single_approved_clip(fresh_db, project):
    _make_clips(fresh_db, project, 1)
    fresh_db.refresh(project)
    delivery = packaging_service.build_package(project)
    assert delivery.clip_count == 1
    Path(delivery.zip_path).unlink()


def test_delivery_excludes_rejected_clips(fresh_db, project):
    clips = _make_clips(fresh_db, project, 10, rejected=3)
    fresh_db.refresh(project)
    ready = packaging_service.validate_ready(project)
    assert len(ready) == 10
    assert all(c.status == ClipStatus.APPROVED for c in ready)


def test_delivery_requires_rendered_files(fresh_db, project):
    clips = _make_clips(fresh_db, project, 10)
    Path(clips[0].output_path).unlink()
    fresh_db.refresh(project)
    with pytest.raises(packaging_service.DeliveryError, match="no rendered video file"):
        packaging_service.build_package(project)


def test_build_zip_contents(fresh_db, project):
    clips = _make_clips(fresh_db, project, 10)
    ass_path = Path(clips[0].output_path).with_suffix(".ass")
    ass_path.write_text("[Script Info]\n", encoding="utf-8")
    srt_path = Path(clips[1].output_path).with_suffix(".srt")
    srt_path.write_text("1\n00:00:00,000 --> 00:00:02,000\nhello\n", encoding="utf-8")
    fresh_db.refresh(project)

    delivery = packaging_service.build_package(project, note="test note")
    zip_path = Path(delivery.zip_path)
    assert zip_path.exists()
    assert zip_path.parent == config.EXPORTS_DIR
    assert delivery.clip_count == 10
    assert delivery.zip_size > 0

    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        videos = [n for n in names if n.startswith("videos/") and n.endswith(".mp4")]
        srts = [n for n in names if n.startswith("captions/") and n.endswith(".srt")]
        asss = [n for n in names if n.startswith("captions/") and n.endswith(".ass")]
        assert len(videos) == 10
        assert len(asss) == 1
        assert len(srts) == 1
        assert "clip_titles.csv" in names
        assert "posting_plan.csv" in names
        assert "README.txt" in names

        # CSV has the required columns and one row per clip
        rows = list(csv.DictReader(io.StringIO(zf.read("clip_titles.csv").decode("utf-8"))))
        assert len(rows) == 10
        assert {"title", "hook", "caption", "cta"} <= set(rows[0].keys())
        assert rows[0]["title"] == "Clip number 1"
        assert rows[0]["hook"] == "Hook 0"

        plan = list(csv.DictReader(io.StringIO(zf.read("posting_plan.csv").decode("utf-8"))))
        assert len(plan) == 10
        assert {"caption", "hashtags", "cta", "price", "score"} <= set(plan[0].keys())
        assert plan[0]["cta"] == "CTA 0"

        # the video bytes really are in the archive
        first = zf.read(videos[0])
        assert len(first) > 100

        readme = zf.read("README.txt").decode("utf-8")
        assert "Clip number 1" in readme
        assert "posting_plan.csv" in readme

    zip_path.unlink()


def test_csv_builder_is_deterministic(fresh_db, project):
    _make_clips(fresh_db, project, 10)
    fresh_db.refresh(project)
    csv_text = packaging_service.build_csv(project, packaging_service.approved_clips(project))
    reader = list(csv.reader(io.StringIO(csv_text)))
    assert reader[0] == packaging_service.CSV_HEADERS
    assert len(reader) == 11
    assert reader[1][0] == "1"


def test_deliver_endpoint_marks_project_delivered(client, fresh_db, project, tmp_path):
    _make_clips(fresh_db, project, 10)
    fresh_db.refresh(project)
    project.status = ProjectStatus.READY_TO_DELIVER
    fresh_db.commit()

    resp = client.post(f"/projects/{project.id}/deliver",
                       data={"notes": "sent to client"}, follow_redirects=False)
    assert resp.status_code == 303

    fresh_db.refresh(project)
    delivery = fresh_db.query(Delivery).one()
    assert project.status == ProjectStatus.DELIVERED
    assert project.delivered_at is not None
    assert delivery.clip_count == 10

    # download works
    dl = client.get(f"/deliveries/{delivery.id}/download")
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("application/zip")
    assert len(dl.content) > 1000

    # page lists it
    page = client.get("/deliveries").text
    assert "clip_titles.csv" in page or ".zip" in page


def test_deliver_endpoint_refuses_incomplete_projects(client, fresh_db, project):
    _make_clips(fresh_db, project, 0, rejected=4)
    fresh_db.refresh(project)
    resp = client.post(f"/projects/{project.id}/deliver", follow_redirects=False)
    assert "err=" in resp.headers["location"]
    assert fresh_db.query(Delivery).count() == 0
    fresh_db.refresh(project)
    assert project.status != ProjectStatus.DELIVERED


def test_delete_delivery_keeps_clips(client, fresh_db, project):
    _make_clips(fresh_db, project, 10)
    fresh_db.refresh(project)
    project.status = ProjectStatus.READY_TO_DELIVER
    fresh_db.commit()
    client.post(f"/projects/{project.id}/deliver", follow_redirects=False)

    delivery = fresh_db.query(Delivery).one()
    zip_path = Path(delivery.zip_path)
    assert zip_path.exists()

    resp = client.post(f"/deliveries/{delivery.id}/delete", follow_redirects=False)
    assert resp.status_code == 303
    assert not zip_path.exists()
    assert fresh_db.query(Delivery).count() == 0
    assert fresh_db.query(Clip).count() == 10  # approved clips survive
    fresh_db.refresh(project)
    assert project.status == ProjectStatus.READY_TO_DELIVER


def test_slugify():
    assert packaging_service.slugify("Hello World!") == "hello-world"
    assert packaging_service.slugify("") == "clip"
    assert "/" not in packaging_service.slugify("a/b c")
