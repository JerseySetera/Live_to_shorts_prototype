"""Real FFmpeg renders for each framing layout (slower, skipped without FFmpeg)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app import config
from app.models import Clip, ClipStatus, JobStatus, Product
from app.services import job_service, video_service

CLIP_START = 5.0
CLIP_END = 25.0


def _render(fresh_db, dummy_video, project, **clip_kwargs):
    project.source_video_path = str(dummy_video)
    project.source_duration = 60.0
    clip = Clip(
        project_id=project.id,
        start_time=CLIP_START,
        end_time=CLIP_END,
        title="Layout clip",
        status=ClipStatus.SELECTED,
        subtitle_enabled=True,
        hook="The price just dropped",
        price_text="₱299",
        offer_text="Buy 1 Take 1",
        cta="Comment MINE",
        **clip_kwargs,
    )
    fresh_db.add(clip)
    fresh_db.commit()

    job = job_service.enqueue(fresh_db, project.id, "render_clip", clip_id=clip.id)
    job_service.run_job(job.id)

    fresh_db.refresh(job)
    fresh_db.refresh(clip)
    return job, clip


def _product_png(path: Path) -> Path:
    command = [
        config.find_binary("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=red:s=240x240", "-frames:v", "1", str(path),
    ]
    subprocess.run(command, check=True, capture_output=True, timeout=120)
    return path


@pytest.mark.parametrize("layout", ["crop", "blur_pad", "vertical"])
def test_layouts_render_a_vertical_clip_with_rich_ass(fresh_db, project, transcript,
                                                      dummy_video, layout):
    job, clip = _render(fresh_db, dummy_video, project, layout=layout)

    assert job.status == JobStatus.COMPLETED, job.error_message
    assert clip.status == ClipStatus.RENDERED

    output = Path(clip.output_path)
    assert output.name == "clip.mp4"
    assert output.exists() and output.stat().st_size > 1000

    info = video_service.probe(output)
    assert (info.width, info.height) == (config.OUTPUT_WIDTH, config.OUTPUT_HEIGHT)
    assert 18.0 <= info.duration <= 22.0

    clip_dir = output.parent
    ass = clip_dir / "clip.ass"
    assert ass.exists()
    document = ass.read_text(encoding="utf-8")
    assert "[Script Info]" in document
    upper = document.upper()  # the default preset sets overlays in caps
    assert "THE PRICE JUST DROPPED" in upper
    assert "₱299" in document and "BUY 1 TAKE 1" in upper
    assert "COMMENT MINE" in upper
    assert "Dialogue:" in document

    # The package still ships a plain SRT next to the burned-in render.
    assert (clip_dir / "clip.srt").exists()


def test_split_without_a_product_image_falls_back_to_blur_pad(
    fresh_db, project, transcript, dummy_video, monkeypatch,
):
    captured: dict = {}
    real_render = video_service.render_clip

    def fake_render(**kwargs):
        captured.update(kwargs)
        Path(kwargs["output"]).write_bytes(b"fake")
        return Path(kwargs["output"])

    monkeypatch.setattr(video_service, "render_clip", fake_render)
    try:
        job, clip = _render(fresh_db, dummy_video, project, layout="split")
    finally:
        monkeypatch.setattr(video_service, "render_clip", real_render)

    assert job.status == JobStatus.COMPLETED, job.error_message
    assert captured["layout"] == "blur_pad"
    assert captured["product_image"] is None


def test_split_with_a_product_image_renders(fresh_db, project, transcript,
                                            dummy_video, tmp_path):
    image = _product_png(tmp_path / "product.png")
    product = Product(project_id=project.id, name="Cotton Tee", price_text="₱299",
                      image_path=str(image))
    fresh_db.add(product)
    fresh_db.commit()

    job, clip = _render(fresh_db, dummy_video, project, layout="split", product_id=product.id)

    assert job.status == JobStatus.COMPLETED, job.error_message
    output = Path(clip.output_path)
    assert output.exists() and output.stat().st_size > 1000
    assert (output.parent / "product.png").exists()
    assert video_service.probe(output).height == config.OUTPUT_HEIGHT
