"""Local file handling: safe names, uploads, thumbnails, cleanup.

Rule #12 of the brief: the original recording is never overwritten.
"""

from __future__ import annotations

import os
import re
import shutil
import unicodedata
from pathlib import Path
from typing import BinaryIO

from app import config

_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")

# A four-hour 4K livestream at ~20 Mbps is ~38 GB, so the hard cap is a
# sanity limit only; the real limit is free disk space (checked up front).
MAX_UPLOAD_BYTES = 80 * 1024 * 1024 * 1024
# Keep this much disk free after an upload for renders, proxies and the DB.
DISK_RESERVE_BYTES = 2 * 1024 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024  # 1 MB


def _gb(value: float) -> str:
    return f"{value / 1024 ** 3:.1f} GB"


def space_problem(incoming_bytes: int, folder: Path) -> str:
    """Human-readable reason an upload of this size cannot fit, or ''."""
    if incoming_bytes > MAX_UPLOAD_BYTES:
        return (
            f"File is {_gb(incoming_bytes)} - over the {_gb(MAX_UPLOAD_BYTES)} upload limit. "
            "Use 'Link a file on this computer' instead (no copy is made)."
        )
    try:
        folder.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(str(folder)).free
    except OSError:
        return ""
    if incoming_bytes and incoming_bytes + DISK_RESERVE_BYTES > free:
        return (
            f"Not enough disk space: the file is {_gb(incoming_bytes)} but only {_gb(free)} is free "
            f"(keep {_gb(DISK_RESERVE_BYTES)} spare). Free up space, or use 'Link a file on this "
            "computer' so no copy is made."
        )
    return ""


async def save_stream(chunks, dest: Path) -> int:
    """Write an async byte stream (raw request body) to disk. Returns bytes."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with dest.open("wb") as handle:
        async for chunk in chunks:
            if not chunk:
                continue
            written += len(chunk)
            if written > MAX_UPLOAD_BYTES:
                raise ValueError(f"File is larger than the {_gb(MAX_UPLOAD_BYTES)} upload limit.")
            handle.write(chunk)
    return written


def safe_filename(name: str, fallback: str = "video") -> str:
    """Strip path separators and unicode oddities from a client filename."""
    name = (name or "").replace("\\", "/").split("/")[-1]
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    name = _SAFE_RE.sub("_", name).strip("._")
    if not name:
        name = fallback
    return name[:180]


def has_allowed_extension(filename: str, allowed: set[str] | None = None) -> bool:
    allowed = allowed or config.ALLOWED_VIDEO_EXTENSIONS
    return Path(filename or "").suffix.lower() in allowed


def unique_path(folder: Path, filename: str) -> Path:
    """Return a path that does not exist yet (never overwrite an existing file)."""
    candidate = folder / filename
    if not candidate.exists():
        return candidate
    stem, suffix = candidate.stem, candidate.suffix
    counter = 1
    while True:
        new_name = f"{stem}_{counter}{suffix}"
        candidate = folder / new_name
        if not candidate.exists():
            return candidate
        counter += 1


def project_upload_dir(project_id: int) -> Path:
    folder = config.UPLOADS_DIR / f"project_{project_id}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


async def save_upload(upload, dest: Path) -> int:
    """Stream an UploadFile to disk. Returns bytes written."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with dest.open("wb") as handle:
        while True:
            chunk = await upload.read(CHUNK_SIZE)
            if not chunk:
                break
            written += len(chunk)
            if written > MAX_UPLOAD_BYTES:
                handle.close()
                dest.unlink(missing_ok=True)
                raise ValueError(f"File is larger than the {_gb(MAX_UPLOAD_BYTES)} upload limit.")
            handle.write(chunk)
    return written


def move_into_place(temp_path: Path, final_path: Path) -> Path:
    """Move a completed upload. Never replaces an existing file."""
    final_path = unique_path(final_path.parent, final_path.name)
    shutil.move(str(temp_path), str(final_path))
    return final_path


def file_size(path: str | Path) -> float:
    try:
        return float(Path(path).stat().st_size)
    except OSError:
        return 0.0


def make_thumbnail(source: str | Path, dest: Path, seek: float = 1.0) -> Path | None:
    """Grab one frame with FFmpeg, then normalize it with Pillow.

    Returns None when the source cannot be decoded (caller keeps going).
    """
    from PIL import Image

    ffmpeg = config.find_binary("ffmpeg")
    if not ffmpeg:
        return None

    dest.parent.mkdir(parents=True, exist_ok=True)
    temp_png = config.TEMP_DIR / f"thumb_{dest.stem}_{os.getpid()}.png"
    temp_png.parent.mkdir(parents=True, exist_ok=True)

    import subprocess

    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{max(0.0, seek):.3f}",
        "-i", str(source),
        "-frames:v", "1",
        str(temp_png),
    ]
    try:
        subprocess.run(cmd, capture_output=True, timeout=60)
        if not temp_png.exists():
            # Retry at t=0 for very short clips
            subprocess.run(cmd[:6] + ["0"] + cmd[7:], capture_output=True, timeout=60)
        if not temp_png.exists():
            return None
        with Image.open(temp_png) as img:
            img = img.convert("RGB")
            img.thumbnail((640, 1200), Image.LANCZOS)
            img.save(dest, "JPEG", quality=84, optimize=True)
        return dest
    except Exception:
        return None
    finally:
        temp_png.unlink(missing_ok=True)


def delete_path(path: str | Path) -> bool:
    """Delete a file or a small folder tree. Returns True when something went away."""
    if not path:
        return False
    target = Path(path)
    try:
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            return True
        if target.exists():
            target.unlink()
            return True
    except OSError:
        return False
    return False


def cleanup_partial_upload(path: Path) -> None:
    """Remove a rejected upload so no broken files are left behind."""
    delete_path(path)


def iter_files(folder: Path) -> list[Path]:
    if not folder.exists():
        return []
    return sorted(p for p in folder.rglob("*") if p.is_file())


def write_text(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)
    return path


def copy_file(src: Path, dest: Path) -> Path:
    dest = unique_path(dest.parent, dest.name)
    shutil.copy2(str(src), str(dest))
    return dest


def open_binary(path: Path) -> BinaryIO:  # pragma: no cover - trivial
    return path.open("rb")


# ------------------------------------------------------------ review proxy --
# The proxy file can be locked by a browser that is still playing it (Windows
# refuses to delete an open file), so it is bound to its source by a tiny
# stamp file instead of by timestamps: a stale proxy is simply never used.


def proxy_path(project_id: int) -> Path:
    return config.PROXIES_DIR / f"project_{project_id}.mp4"


def _proxy_stamp_path(project_id: int) -> Path:
    return config.PROXIES_DIR / f"project_{project_id}.source.txt"


def _source_signature(source: str | Path) -> str:
    path = Path(str(source or ""))
    try:
        stat = path.stat()
    except OSError:
        return ""
    return f"{path.resolve()}|{stat.st_size}|{int(stat.st_mtime)}"


def proxy_is_current(project_id: int, source: str | Path) -> bool:
    proxy = proxy_path(project_id)
    signature = _source_signature(source)
    if not signature or not proxy.exists():
        return False
    try:
        return _proxy_stamp_path(project_id).read_text(encoding="utf-8").strip() == signature
    except OSError:
        return False


def mark_proxy_current(project_id: int, source: str | Path) -> None:
    signature = _source_signature(source)
    if signature:
        write_text(_proxy_stamp_path(project_id), signature)


def drop_proxy(project_id: int) -> None:
    delete_path(_proxy_stamp_path(project_id))
    delete_path(proxy_path(project_id))

