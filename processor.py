"""Source video fetcher and low-RAM FFmpeg standardizer (no branding or captions)."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import yt_dlp

logger = logging.getLogger(__name__)


def download_video(url: str, dest_dir: Path, job_id: int) -> tuple[Path, str]:
    """Download video (capped at 1080p to save RAM & egress) and return (path, title)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    out_template = str(dest_dir / f"job_{job_id}_raw.%(ext)s")

    ydl_opts = {
        "outtmpl": out_template,
        "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best[height<=1080]/best",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "socket_timeout": 30,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        title = str(info.get("title") or "Roblox Short").strip()
        filename = Path(ydl.prepare_filename(info))
        mp4_path = filename.with_suffix(".mp4")
        if mp4_path.exists():
            return mp4_path, title
        if filename.exists():
            return filename, title

    matches = list(dest_dir.glob(f"job_{job_id}_raw.*"))
    if not matches:
        raise FileNotFoundError(f"Download completed but no file found for job {job_id}")
    return matches[0], title


def standardize_video(
    input_path: Path,
    output_path: Path,
    *,
    preset: str = "balanced",
    vertical_9_16: bool = True,
    delete_input: bool = False,
) -> Path:
    """
    Re-render video via ``video_processor`` (anti-fingerprint filters, Adobe metadata,
    BT.709 H.264/AAC MP4). Kept as a synchronous wrapper for backwards compatibility.
    """
    from video_processor import process_video_sync

    result = process_video_sync(
        input_path,
        output_path,
        preset=preset,
        vertical_9_16=vertical_9_16,
        update_db=False,
        delete_input=delete_input,
    )
    return result.file_path
