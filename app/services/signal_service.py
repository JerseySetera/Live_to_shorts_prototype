"""Local audio + visual signal analysis for clip detection.

No cloud service and no GPU model: FFmpeg decodes the recording once for audio
and once at a small frame size for motion/scene changes, and NumPy turns those
streams into per-second numbers. That is the "what was the room doing" half of
Clips Kitty's scoring, adapted so it runs on an ordinary seller's laptop.

Signals returned (one value per second unless noted):

  audio.rms       loudness relative to the loudest part of *this* stream
  audio.burst     laughter/applause shaped energy changes inside the second
  audio.score     fused loudness + burst, 0..1
  visual.motion   frame-to-frame movement, 0..1
  visual.scene    scene-cut density, 0..1
  visual.scene_cuts  timestamps (seconds) of hard cuts
  combined        baseline audio + visual score, 0..1
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable

import numpy as np

from app import config

AUDIO_RATE = 8000
VISUAL_WIDTH = 96
VISUAL_HEIGHT = 54
VISUAL_FPS = 2
# Browser review copy written during the motion pass.
PROXY_SHORT_SIDE = 540
PROXY_FPS = 15


class SignalError(RuntimeError):
    """Raised when FFmpeg cannot decode the recording for analysis."""


def _ffmpeg() -> str:
    binary = config.find_binary("ffmpeg")
    if not binary:
        raise SignalError(
            "FFmpeg was not found. Install FFmpeg and add it to PATH, or set "
            "LTS_FFMPEG_DIR. Signal analysis reads the recording with FFmpeg."
        )
    return binary


def _normalise(values: list[float], percentile: float = 95.0) -> list[float]:
    """Scale a signal against its own high percentile.

    A quiet podcast and a shouting live sale both produce useful peaks; a fixed
    threshold would only work for one of them.
    """
    if not values:
        return []
    array = np.asarray(values, dtype=np.float32)
    array = np.nan_to_num(array, nan=0.0, posinf=0.0, neginf=0.0)
    ceiling = float(np.percentile(array, percentile)) if array.size else 0.0
    if ceiling <= 1e-6:
        ceiling = float(array.max()) if array.size else 0.0
    if ceiling <= 1e-6:
        return [0.0] * len(values)
    return [round(float(min(1.0, max(0.0, v / ceiling))), 4) for v in array]


def _fit(values: list[float], length: int) -> list[float]:
    if len(values) >= length:
        return values[:length]
    return values + [0.0] * (length - len(values))


# ---------------------------------------------------------------- audio ------


def analyze_audio(
    path: str | Path,
    duration: float,
    *,
    progress_cb: Callable[[float], None] | None = None,
) -> dict:
    """Decode mono 8 kHz PCM and measure loudness/burst per second."""
    duration = max(1.0, float(duration or 0.0))
    expected = int(np.ceil(duration))
    chunk_bytes = AUDIO_RATE * 2  # one second of int16 mono

    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-loglevel", "error",
        "-i", str(path),
        "-vn",
        "-ac", "1",
        "-ar", str(AUDIO_RATE),
        "-f", "s16le",
        "-",
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:  # pragma: no cover - depends on the machine
        raise SignalError(f"Could not start FFmpeg for audio analysis: {exc}") from exc

    rms_values: list[float] = []
    peak_values: list[float] = []
    burst_values: list[float] = []
    processed = 0
    try:
        assert proc.stdout is not None
        while True:
            raw = proc.stdout.read(chunk_bytes)
            if not raw:
                break
            samples = np.frombuffer(raw, dtype=np.int16)
            if samples.size == 0:
                continue
            signal = samples.astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(np.square(signal))))
            peak = float(np.max(np.abs(signal)))
            rms_values.append(rms)
            peak_values.append(peak)

            # 100 ms sub-windows: laughter/applause is spiky, speech is steady.
            sub = np.array_split(signal, 10)
            sub_rms = np.asarray([float(np.sqrt(np.mean(np.square(s)))) for s in sub], dtype=np.float32)
            mean = float(sub_rms.mean()) if sub_rms.size else 0.0
            std = float(sub_rms.std()) if sub_rms.size else 0.0
            burst = std / (mean + 1e-6)
            peak_count = float(np.count_nonzero(sub_rms > mean * 1.8)) / max(1, sub_rms.size)
            burst_values.append(burst + peak_count)

            processed += 1
            if progress_cb and processed % 5 == 0:
                progress_cb(min(0.99, processed / max(1, expected)))
    finally:
        try:
            proc.stdout.close() if proc.stdout else None
        except OSError:
            pass
        proc.wait()
        if progress_cb:
            progress_cb(1.0)

    if not rms_values:
        return {
            "available": False,
            "rms": [0.0] * expected,
            "peak": [0.0] * expected,
            "burst": [0.0] * expected,
            "score": [0.0] * expected,
        }

    rms_norm = _fit(_normalise(rms_values), expected)
    burst_norm = _fit(_normalise(burst_values, percentile=98), expected)
    score = [round(0.68 * a + 0.32 * b, 4) for a, b in zip(rms_norm, burst_norm)]
    return {
        "available": True,
        "rms": rms_norm,
        "peak": _fit(_normalise(peak_values), expected),
        "burst": burst_norm,
        "score": score,
    }


# ---------------------------------------------------------------- visual -----


def build_visual_command(
    ffmpeg_bin: str,
    path: str | Path,
    *,
    hwaccel: str | None = None,
    proxy_path: str | Path | None = None,
    threads: int | None = None,
) -> list[str]:
    """FFmpeg argv for the motion pass (pure function, unit-tested).

    * ``-skip_frame bidir`` skips B-frames: the motion signal only needs two
      frames a second, and on a 4K HEVC livestream this cuts decode work ~30%.
    * ``-threads`` caps decoder threads: each 4K frame thread holds its own
      reference frames, so "all cores" costs ~0.5 GB RAM for little gain.
    * When ``proxy_path`` is given the same decode also writes a small H.264
      review copy, so the browser never has to play a 4K/HEVC original.
    """
    cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y"]
    if hwaccel:
        cmd += ["-hwaccel", hwaccel]
    if threads:
        cmd += ["-threads", str(int(threads))]
    cmd += ["-skip_frame", "bidir", "-i", str(path)]
    signal_chain = f"fps={VISUAL_FPS},scale={VISUAL_WIDTH}:{VISUAL_HEIGHT},format=gray"
    if not proxy_path:
        cmd += ["-an", "-vf", signal_chain, "-f", "rawvideo", "-"]
        return cmd
    short = PROXY_SHORT_SIDE
    proxy_chain = (
        f"fps={PROXY_FPS},"
        f"scale='if(gt(iw,ih),-2,{short})':'if(gt(iw,ih),{short},-2)',format=yuv420p"
    )
    cmd += [
        "-filter_complex", f"[0:v:0]split=2[s][p];[s]{signal_chain}[sig];[p]{proxy_chain}[px]",
        "-map", "[sig]", "-f", "rawvideo", "-",
        "-map", "[px]", "-map", "0:a:0?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-g", str(PROXY_FPS * 2),
        "-c:a", "aac", "-b:a", "96k", "-ac", "2",
        "-movflags", "+faststart",
        str(proxy_path),
    ]
    return cmd


def _visual_attempts(proxy_path: Path | None) -> list[tuple[str | None, Path | None]]:
    """GPU decode first when available, then plain CPU, then without proxy."""
    attempts: list[tuple[str | None, Path | None]] = []
    hw = config.hw_decode_accel()
    if hw:
        attempts.append((hw, proxy_path))
    attempts.append((None, proxy_path))
    if proxy_path is not None:
        attempts.append((None, None))
    return attempts


def analyze_visual(
    path: str | Path,
    duration: float,
    *,
    progress_cb: Callable[[float], None] | None = None,
    proxy_path: str | Path | None = None,
) -> dict:
    """Decode tiny grayscale frames and measure motion + hard cuts per second.

    Tries GPU decode, then CPU, then CPU without the review proxy, so one
    driver hiccup never costs the operator the whole analysis.
    """
    duration = max(1.0, float(duration or 0.0))
    expected = int(np.ceil(duration))
    final_proxy = Path(proxy_path) if proxy_path else None
    temp_proxy = final_proxy.with_name(final_proxy.stem + ".partial.mp4") if final_proxy else None

    motion_values: list[float] = []
    scene_cuts: list[float] = []
    proxy_written = False
    for hwaccel, proxy in _visual_attempts(temp_proxy):
        if proxy is not None:
            proxy.parent.mkdir(parents=True, exist_ok=True)
        cmd = build_visual_command(
            _ffmpeg(), path, hwaccel=hwaccel, proxy_path=proxy, threads=config.worker_threads()
        )
        motion_values, scene_cuts, ok = _run_visual_pass(cmd, duration, progress_cb)
        if ok and motion_values:
            if proxy is not None and proxy.exists() and proxy.stat().st_size > 0 and final_proxy:
                try:
                    proxy.replace(final_proxy)
                    proxy_written = True
                except OSError:
                    pass
            break
        if proxy is not None:
            proxy.unlink(missing_ok=True)
    if temp_proxy is not None:
        temp_proxy.unlink(missing_ok=True)
    if progress_cb:
        progress_cb(1.0)

    if not motion_values:
        return {
            "available": False,
            "motion": [0.0] * expected,
            "scene": [0.0] * expected,
            "scene_cuts": [],
            "score": [0.0] * expected,
        }

    # Achive per-second motion (VISUAL_FPS frames per bin).
    per_second: list[float] = []
    for second in range(expected):
        start = second * VISUAL_FPS
        end = start + VISUAL_FPS
        window = motion_values[start:end]
        per_second.append(float(np.mean(window)) if window else 0.0)

    motion = _fit(_normalise(per_second), expected)
    scene_counts = [0.0] * expected
    for cut in scene_cuts:
        index = int(cut)
        if 0 <= index < expected:
            scene_counts[index] = min(2.0, scene_counts[index] + 1.0)
    scene = _fit(_normalise(scene_counts, percentile=99), expected)
    score = [round(0.6 * m + 0.4 * s, 4) for m, s in zip(motion, scene)]
    return {
        "available": True,
        "motion": motion,
        "scene": scene,
        "scene_cuts": scene_cuts,
        "score": score,
        "proxy": str(final_proxy) if proxy_written else "",
    }


def _run_visual_pass(
    cmd: list[str],
    duration: float,
    progress_cb: Callable[[float], None] | None,
) -> tuple[list[float], list[float], bool]:
    """Run one FFmpeg motion pass. Returns (motion, cuts, exited_cleanly)."""
    frame_bytes = VISUAL_WIDTH * VISUAL_HEIGHT
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as exc:  # pragma: no cover - depends on the machine
        raise SignalError(f"Could not start FFmpeg for visual analysis: {exc}") from exc

    motion_values: list[float] = []
    scene_cuts: list[float] = []
    previous: np.ndarray | None = None
    frame_index = 0
    try:
        assert proc.stdout is not None
        while True:
            raw = proc.stdout.read(frame_bytes)
            if len(raw) < frame_bytes:
                break
            frame = np.frombuffer(raw, dtype=np.uint8).astype(np.float32)
            if previous is not None:
                diff = float(np.mean(np.abs(frame - previous)))
                motion_values.append(diff)
                # A hard cut moves almost every pixel. Relative to the stream's
                # own motion baseline, so a static studio does not flag.
                baseline = float(np.median(motion_values[-30:])) if motion_values else diff
                if diff > max(16.0, baseline * 3.2):
                    scene_cuts.append(round(frame_index / VISUAL_FPS, 3))
            previous = frame
            frame_index += 1
            if progress_cb and frame_index % 20 == 0:
                elapsed = frame_index / VISUAL_FPS
                progress_cb(min(0.99, elapsed / max(1.0, duration)))
    except BaseException:
        # Cancelled or crashed mid-stream: never leave FFmpeg running.
        if proc.poll() is None:
            proc.kill()
        raise
    finally:
        try:
            proc.stdout.close() if proc.stdout else None
        except OSError:
            pass
        # Normal end: wait so the proxy MP4 gets its index (faststart) written.
        proc.wait()
    return motion_values, scene_cuts, proc.returncode == 0


def analyze_signals(
    path: str | Path,
    duration: float,
    *,
    audio: bool = True,
    visual: bool = True,
    progress_cb: Callable[[float], None] | None = None,
    proxy_path: str | Path | None = None,
) -> dict:
    """Run the enabled passes and return one cached, JSON-friendly payload."""
    expected = int(np.ceil(max(1.0, float(duration or 0.0))))
    result: dict = {
        "bin_seconds": 1.0,
        "duration": round(float(duration or 0.0), 3),
        "audio": {"available": False, "rms": [], "burst": [], "score": []},
        "visual": {"available": False, "motion": [], "scene": [], "scene_cuts": [], "score": []},
        "combined": [0.0] * expected,
    }

    if audio:
        result["audio"] = analyze_audio(
            path,
            duration,
            progress_cb=(lambda p: progress_cb(0.5 * p)) if progress_cb else None,
        )
    if visual:
        result["visual"] = analyze_visual(
            path,
            duration,
            progress_cb=(lambda p: progress_cb(0.5 + 0.5 * p)) if progress_cb else None,
            proxy_path=proxy_path,
        )
    if progress_cb:
        progress_cb(1.0)

    audio_score = _fit(list(result["audio"].get("score") or []), expected)
    visual_score = _fit(list(result["visual"].get("score") or []), expected)
    result["combined"] = [round(0.6 * a + 0.4 * v, 4) for a, v in zip(audio_score, visual_score)]
    return result
