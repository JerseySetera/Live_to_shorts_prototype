"""Phase 4: Send to phone (QR + LAN link) and Overnight mode (watch folder)."""

from __future__ import annotations

import json
import os
import shutil
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from app import config
from app.models import Clip, ClipStatus, ProcessingJob, Project
from app.services import job_service, qr_service, share_service, watch_service


# ------------------------------------------------------------------- QR ----


def test_reed_solomon_matches_the_iso_example():
    data = [32, 91, 11, 120, 209, 114, 220, 77, 67, 64, 236, 17, 236, 17, 236, 17]
    assert qr_service._rs_remainder(data, 10) == [196, 35, 39, 119, 235, 215, 231, 226, 93, 23]


def test_qr_sizes_and_svg():
    assert len(qr_service.matrix("a")) == 21
    assert len(qr_service.matrix("http://192.168.1.23:8765/s/AbCdEfGhIjKlMnOp/")) in (29, 33)
    m = qr_service.matrix("hello")
    assert m[0][:7] == [True] * 7 and m[6][8 - 2] is True  # finder edge, timing start
    doc = qr_service.svg("hello")
    assert doc.startswith("<svg") and 'fill="#000"' in doc
    with pytest.raises(qr_service.QRError):
        qr_service.matrix("x" * 200)


# -------------------------------------------------------------- phone link -


def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, dict(resp.headers), resp.read()


def test_share_serves_only_its_files(tmp_path):
    clip = tmp_path / "c.mp4"
    clip.write_bytes(bytes(range(256)) * 10)
    share = share_service.start(1, [share_service.ShareFile("01_deal.mp4", clip, "Deal", "Tap the basket")],
                                bind_host="127.0.0.1")
    try:
        base = f"http://127.0.0.1:{share.port}/s/{share.token}/"
        status, _, body = _get(base)
        assert status == 200 and b"Deal" in body and b"Tap the basket" in body
        status, headers, body = _get(base + "1.mp4")
        assert status == 200 and len(body) == 2560 and "attachment" in headers["Content-Disposition"]
        status, headers, body = _get(base + "1.mp4", {"Range": "bytes=10-19"})
        assert status == 206 and body == bytes(range(10, 20))
        for bad in (f"http://127.0.0.1:{share.port}/s/wrongtoken/", base + "2.mp4", base + "../../etc",
                    f"http://127.0.0.1:{share.port}/"):
            with pytest.raises(urllib.error.HTTPError) as err:
                _get(bad)
            assert err.value.code == 404
    finally:
        share_service.stop()
    assert share_service.current() is None


def test_share_expires(tmp_path):
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"x")
    share = share_service.start(1, [share_service.ShareFile("a.mp4", clip, "A", "")], bind_host="127.0.0.1",
                                lifetime=0.2)
    time.sleep(0.4)
    with pytest.raises(urllib.error.HTTPError):
        _get(f"http://127.0.0.1:{share.port}/s/{share.token}/")
    share_service.stop()


def test_phone_page_flow(client, fresh_db, project, monkeypatch):
    assert "Approve clips in" in client.get(f"/projects/{project.id}/phone").text
    out_dir = config.CLIPS_DIR / f"phone_{project.id}"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "clip.mp4").write_bytes(b"\x00" * 32)
    fresh_db.add(Clip(project_id=project.id, start_time=0, end_time=20, title="Court deal", cta="Comment MINE",
                      caption="Court ₱190", status=ClipStatus.APPROVED, output_path=str(out_dir / "clip.mp4")))
    fresh_db.commit()
    real_start = share_service.start
    monkeypatch.setattr(share_service, "start", lambda pid, files, **kw: real_start(pid, files, bind_host="127.0.0.1"))
    try:
        client.post(f"/projects/{project.id}/phone")
        page = client.get(f"/projects/{project.id}/phone").text
        assert "<svg" in page and "Turn off the link now" in page and "/s/" in page
        client.post(f"/projects/{project.id}/phone/stop")
        assert share_service.current() is None
    finally:
        share_service.stop()


# ---------------------------------------------------------- overnight mode -


@pytest.fixture()
def watch_dir(tmp_path):
    watch_service._seen.clear()
    watch_service._failed.clear()
    folder = tmp_path / "lives"
    folder.mkdir()
    return folder


def _settings(folder, **kw):
    s = dict(config.load_settings())
    s.update({"overnight_enabled": True, "overnight_folder": str(folder), "overnight_render": True,
              "overnight_platform": "Facebook Live"}, **kw)
    return s


def test_watch_waits_until_the_file_stops_growing(fresh_db, watch_dir, dummy_video, monkeypatch):
    from app.services import transcription_service

    monkeypatch.setattr(transcription_service, "available", lambda: {"available": True})
    video = watch_dir / "Live Dec 2.mp4"
    shutil.copy(dummy_video, video)
    old = time.time() - 300
    os.utime(video, (old, old))
    settings = _settings(watch_dir)
    assert watch_service.scan(settings) == []  # first look: remember the size
    started = watch_service.scan(settings)  # unchanged: start
    assert len(started) == 1
    project = fresh_db.get(Project, started[0])
    assert project.project_name == "Live Dec 2" and project.platform == "Facebook Live"
    job = fresh_db.query(ProcessingJob).filter_by(project_id=project.id).one()
    assert job.job_type == "transcribe" and json.loads(job.payload_json)["then_render"] is True
    assert watch_service.scan(settings) == []  # never twice


def test_watch_ignores_fresh_and_bad_files(fresh_db, watch_dir):
    fresh = watch_dir / "recording.mp4"
    fresh.write_bytes(b"still writing")
    (watch_dir / "notes.txt").write_text("x")
    settings = _settings(watch_dir)
    watch_service.scan(settings)
    assert watch_service.scan(settings) == []  # too new
    old = time.time() - 300
    os.utime(fresh, (old, old))
    watch_service.scan(settings)
    assert watch_service.scan(settings) == []  # not a real video: skipped, remembered
    assert str(fresh.resolve()).lower() in watch_service._failed
    assert watch_service.scan(dict(settings, overnight_enabled=False)) == []


def test_after_analysis_best_clips_are_picked_and_rendered(fresh_db, project):
    project.target_clip_count = 2
    for i, (score, pid) in enumerate([(9, 1), (8, 1), (7, 2), (6, 3)]):
        fresh_db.add(Clip(project_id=project.id, start_time=i * 40, end_time=i * 40 + 20, title=f"C{i}",
                          category="Price drop", product_name=f"P{pid}", score=score, status=ClipStatus.CANDIDATE,
                          transcript_evidence=f"text {i}"))
    fresh_db.commit()
    job = job_service.enqueue(fresh_db, project.id, "analyze", payload={"then_render": True})
    job_service._chain_next(fresh_db, job)
    fresh_db.refresh(project)
    picked = sorted(c.title for c in project.clips if c.status == ClipStatus.SELECTED)
    assert picked == ["C0", "C2"]  # C1 is a look-alike of C0 (same product, same moment type)
    renders = fresh_db.query(ProcessingJob).filter_by(project_id=project.id, job_type="render_clip").count()
    assert renders == 2


def test_overnight_settings_need_folder_and_rights(client, tmp_path):
    before = dict(config.load_settings())
    try:
        r = client.post("/settings/overnight", data={"overnight_enabled": "on", "overnight_folder": str(tmp_path)},
                        follow_redirects=False)
        assert "Tick+the+box" in r.headers["location"] and not config.load_settings()["overnight_enabled"]
        r = client.post("/settings/overnight", data={"overnight_enabled": "on", "overnight_rights": "on",
                                                     "overnight_folder": str(tmp_path / "nope")}, follow_redirects=False)
        assert "Folder+not+found" in r.headers["location"]
        client.post("/settings/overnight", data={"overnight_enabled": "on", "overnight_rights": "on",
                                                 "overnight_folder": str(tmp_path), "overnight_render": "on"})
        assert config.load_settings()["overnight_enabled"] is True
        assert "Overnight mode" in client.get("/settings").text
    finally:
        config.save_settings(before)
