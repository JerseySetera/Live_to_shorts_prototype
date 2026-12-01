"""End-to-end analysis orchestration on a transcript-only project."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import config
from app.models import Clip, ClipStatus
from app.services import analysis_service, subtitle_service


def _analyze(db, project, **payload):
    payload.setdefault("use_llm", False)
    payload.setdefault("quality_bar", 0)
    payload.setdefault("max_candidates", 5)
    return analysis_service.analyze_project(db, project, payload=payload)


def test_analysis_requires_a_transcript(fresh_db, project):
    with pytest.raises(analysis_service.AnalysisError, match="Transcribe"):
        analysis_service.analyze_project(fresh_db, project)


def test_analysis_requires_timestamped_segments(fresh_db, project):
    from app.models import Transcript

    fresh_db.add(Transcript(project_id=project.id, transcript_text="hi", segments_json="[]"))
    fresh_db.commit()
    fresh_db.refresh(project)

    with pytest.raises(analysis_service.AnalysisError, match="timestamped"):
        analysis_service.analyze_project(fresh_db, project)


def test_analysis_creates_candidates_and_summary(fresh_db, project, transcript):
    result = _analyze(fresh_db, project)

    assert result["candidate_count"] >= 1
    assert result["analysis_path"]
    assert Path(result["analysis_path"]).exists()

    clips = fresh_db.query(Clip).all()
    assert len(clips) == result["candidate_count"]
    for clip in clips:
        assert clip.origin == "analysis"
        assert clip.status == ClipStatus.CANDIDATE
        assert clip.title and clip.category in config.CLIP_CATEGORIES
        assert clip.score >= 0
        assert json.loads(clip.score_breakdown_json)

    summary = analysis_service.summary(project)
    assert summary["candidate_count"] == result["candidate_count"]
    assert summary["layout"] in config.CLIP_LAYOUTS
    assert summary["signals"]["seconds"] == 0  # text-only fixture, no media

    analysis_file = json.loads(Path(result["analysis_path"]).read_text(encoding="utf-8"))
    assert analysis_file["version"] == 2
    assert analysis_file["chat"]["count"] == 0
    assert len(analysis_file["candidates"]) == result["candidate_count"]


def test_analysis_keeps_manual_and_selected_work(fresh_db, project, transcript):
    _analyze(fresh_db, project, max_candidates=4)
    fresh_db.expire_all()

    generated = fresh_db.query(Clip).filter(Clip.origin == "analysis").all()
    keep_selected = generated[0]
    keep_selected.status = ClipStatus.SELECTED
    manual = Clip(project_id=project.id, start_time=0, end_time=30,
                  status=ClipStatus.CANDIDATE, origin="manual", title="My manual clip")
    fresh_db.add(manual)
    fresh_db.commit()
    manual_id = manual.id
    selected_id = keep_selected.id

    result = _analyze(fresh_db, project, max_candidates=2)
    fresh_db.expire_all()

    assert fresh_db.get(Clip, manual_id) is not None
    assert fresh_db.get(Clip, selected_id).status == ClipStatus.SELECTED

    regenerated = fresh_db.query(Clip).filter(
        Clip.origin == "analysis", Clip.status == ClipStatus.CANDIDATE,
    ).all()
    assert len(regenerated) == result["candidate_count"]


def test_analysis_below_quality_bar_persists_summary_but_keeps_old_clips(fresh_db, project, transcript):
    first = _analyze(fresh_db, project)
    fresh_db.expire_all()
    before_ids = {clip.id for clip in fresh_db.query(Clip).all()}
    assert before_ids

    with pytest.raises(analysis_service.AnalysisError, match="quality bar"):
        _analyze(fresh_db, project, quality_bar=100)

    fresh_db.refresh(project)
    assert analysis_service.summary(project)["candidate_count"] == 0
    assert first["analysis_path"] == project.analysis_path
    assert Path(project.analysis_path).exists()

    # Nothing was deleted just because the new pass found nothing.
    after_ids = {clip.id for clip in fresh_db.query(Clip).all()}
    assert after_ids == before_ids


def test_analysis_reads_chat_replay(fresh_db, project, transcript, tmp_path):
    chat_file = tmp_path / "chat.csv"
    chat_file.write_text(
        "Time,User,Message\n"
        "00:00:22,ana,mine po size M\n"
        "00:00:33,ben,magkano po?\n"
        "00:00:44,cara,sold na ba?\n",
        encoding="utf-8",
    )
    project.chat_path = str(chat_file)
    fresh_db.commit()

    result = _analyze(fresh_db, project)
    fresh_db.refresh(project)
    summary = analysis_service.summary(project)
    assert summary["chat"]["count"] == 3
    assert result["chat"]["unique_users"] == 3

    evidence = [clip.chat_evidence for clip in fresh_db.query(Clip).all()]
    assert any("ana" in text or "ben" in text or "cara" in text for text in evidence)


def test_analysis_tolerates_missing_source_media(fresh_db, project, transcript):
    project.source_video_path = str(config.UPLOADS_DIR / "does_not_exist.mp4")
    fresh_db.commit()
    fresh_db.refresh(project)

    result = _analyze(fresh_db, project)
    assert result["candidate_count"] >= 1
    assert result["warnings"] == []


def test_summary_handles_broken_json(project):
    project.analysis_json = "not json"
    assert analysis_service.summary(project) == {}


def test_shifted_segments_feed_the_ass_builder(transcript):
    segments = subtitle_service.load_json_segments(transcript.segments_json)
    shifted = subtitle_service.clip_segments(segments, 30, 60)
    assert shifted
    assert shifted[0]["start"] == 0.0
    assert all(segment["end"] <= 30 for segment in shifted)
