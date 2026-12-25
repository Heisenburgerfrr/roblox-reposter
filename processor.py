"""Source video fetcher and low-RAM FFmpeg standardizer (no branding or captions)."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import requests
import yt_dlp

from config import SECRETS_DIR

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def _is_tiktok_url(url: str) -> bool:
    u = url.lower()
    return "tiktok.com" in u or "vm.tiktok.com" in u or "vt.tiktok.com" in u


def _download_tiktok_tikwm(url: str, dest_dir: Path, job_id: int) -> tuple[Path, str, str]:
    """Fallback TikTok downloader via tikwm.com API when yt-dlp hits anti-bot blocks."""
    logger.info("Job #%d: falling back to tikwm API for TikTok URL", job_id)
    resp = requests.post(
        "https://www.tikwm.com/api/",
        data={"url": url, "hd": 1},
        headers=DEFAULT_HEADERS,
        timeout=30,
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("code") != 0 or not payload.get("data"):
        raise RuntimeError(f"tikwm API failed: {payload.get('msg') or payload}")

    data = payload["data"]
    media_url = data.get("hdplay") or data.get("play") or data.get("wmplay")
    if not media_url:
        raise RuntimeError("tikwm API returned no downloadable video URL.")

    raw_title = str(data.get("title") or "Roblox Short").strip()
    title = raw_title
    caption = raw_title
    out_path = dest_dir / f"job_{job_id}_raw.mp4"

    with requests.get(media_url, headers=DEFAULT_HEADERS, stream=True, timeout=60) as dl:
        dl.raise_for_status()
        with out_path.open("wb") as f:
            for chunk in dl.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)

    if not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError("tikwm downloaded an empty file.")
    return out_path, title, caption


def download_video(url: str, dest_dir: Path, job_id: int) -> tuple[Path, str, str]:
    """Download video in maximum available quality from YouTube, Instagram, or TikTok.
    Returns (file_path, title, caption).
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    out_template = str(dest_dir / f"job_{job_id}_raw.%(ext)s")

    ydl_opts: dict = {
        "outtmpl": out_template,
        # Grab the absolute highest resolution & bitrate available, then merge to MP4.
        "format": "bestvideo*+bestaudio/best",
        "format_sort": ["res", "fps", "vbr", "abr", "vcodec:h264", "acodec:m4a"],
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "socket_timeout": 30,
        "http_headers": DEFAULT_HEADERS,
    }

    cookies_file = SECRETS_DIR / "cookies.txt"
    if cookies_file.exists():
        ydl_opts["cookiefile"] = str(cookies_file)

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            title = str(info.get("title") or "Roblox Short").strip()
            caption = str(info.get("description") or title).strip()
            filename = Path(ydl.prepare_filename(info))
            mp4_path = filename.with_suffix(".mp4")
            if mp4_path.exists():
                return mp4_path, title, caption
            if filename.exists():
                return filename, title, caption

        matches = list(dest_dir.glob(f"job_{job_id}_raw.*"))
        if not matches:
            raise FileNotFoundError(f"Download completed but no file found for job {job_id}")
        return matches[0], title, caption
    except Exception as ydl_exc:
        if _is_tiktok_url(url):
            logger.warning("yt-dlp failed for TikTok (%s); trying tikwm fallback.", ydl_exc)
            return _download_tiktok_tikwm(url, dest_dir, job_id)
        raise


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
