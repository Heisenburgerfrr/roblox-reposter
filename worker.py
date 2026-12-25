"""Sequential single-job worker for low-RAM Azure VM (memoxz, 1 GiB RAM)."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from pathlib import Path

import requests

from config import (
    FFMPEG_PRESET,
    FFMPEG_TIMEOUT,
    MAX_CONCURRENT_RENDERS,
    TMP_DIR,
    VIDEO_FILTER_PRESET,
    VIDEO_VERTICAL_9_16,
    get_secret,
    load_accounts,
)
from db import claim_next_job, init_db, update_job
from processor import download_video
from publishers.instagram import publish_reel
from publishers.youtube import publish_short
from render_queue import RenderQueue
from video_processor import process_video_queued

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("roblox-worker")

POLL_INTERVAL_SEC = 0.5
_render_queue = RenderQueue(max_concurrent_renders=MAX_CONCURRENT_RENDERS)
_TG_SESSION = requests.Session()
_BOT_TOKEN_CACHE: str | None = None


def _get_bot_token() -> str:
    global _BOT_TOKEN_CACHE
    if _BOT_TOKEN_CACHE is None:
        _BOT_TOKEN_CACHE = get_secret("TELEGRAM_BOT_TOKEN")
    return _BOT_TOKEN_CACHE


def _render_bar(pct: int, width: int = 10) -> str:
    filled = max(0, min(width, round(width * pct / 100)))
    return "▓" * filled + "░" * (width - filled)


def _icon(platform: str) -> str:
    return "📸" if platform == "instagram" else "▶️" if platform == "youtube" else "📺"


def _friendly_error(raw: str) -> str:
    """Turn noisy yt-dlp/API errors into short, readable messages."""
    text = (raw or "Unknown error").strip()
    low = text.lower()
    if "tiktok" in low and ("unexpected response" in low or "blocked" in low):
        return "TikTok blocked the request (both yt-dlp and fallback failed). Try again in a moment."
    if "login required" in low or "cookies" in low:
        return "Platform asked for login/cookies. Add secrets/cookies.txt to unlock."
    if "video unavailable" in low or "private video" in low:
        return "This video is private, deleted, or unavailable."
    # Strip boilerplate yt-dlp GitHub report suffix
    for marker in ("; please report this issue", "please report this issue"):
        idx = low.find(marker)
        if idx != -1:
            text = text[:idx].strip()
    text = text.replace("ERROR:", "").strip()
    return text[:180]


def _send_or_edit_telegram(
    chat_id: int,
    text: str,
    msg_id: int | None = None,
    reply_markup: dict | None = None,
) -> None:
    token = _get_bot_token()
    if not token:
        return
    base = f"https://api.telegram.org/bot{token}"
    payload: dict = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    try:
        if msg_id:
            resp = _TG_SESSION.post(
                f"{base}/editMessageText",
                json={**payload, "message_id": msg_id},
                timeout=15,
            )
            if resp.ok:
                return
        _TG_SESSION.post(
            f"{base}/sendMessage",
            json=payload,
            timeout=15,
        )
    except Exception as exc:
        logger.debug("Telegram notification failed: %s", exc)


def _cleanup_files(*paths: Path | None) -> None:
    for p in paths:
        if p and p.exists():
            try:
                p.unlink()
            except Exception as exc:
                logger.warning("Failed to delete %s: %s", p, exc)


def _build_caption(base_caption: str, default_hashtags: str, max_len: int) -> str:
    """Append platform hashtags that aren't already present in the source caption."""
    base = (base_caption or "").strip()
    existing_lower = base.lower()
    extra = [
        tag for tag in default_hashtags.split()
        if tag.startswith("#") and tag.lower() not in existing_lower
    ]
    if extra:
        tag_line = " ".join(extra)
        combined = f"{base}\n\n{tag_line}" if base else tag_line
    else:
        combined = base
    return combined[:max_len]


def process_job(job: dict) -> None:
    job_id = int(job["id"])
    chat_id = int(job["telegram_chat_id"])
    msg_id = job.get("status_msg_id")
    account_key = str(job["target_account"])
    url = str(job["source_url"])

    accounts = load_accounts()
    account = accounts.get(account_key)
    if not account:
        err = f"Account '{account_key}' not found in accounts.yaml."
        update_job(job_id, status="failed", error_message=err)
        _send_or_edit_telegram(chat_id, f"Job #{job_id} failed: {err}", msg_id)
        return

    raw_path: Path | None = None
    out_path: Path | None = None
    badge = _icon(account.platform)
    label = html.escape(account.label)
    header = f"<b>{badge} Job #{job_id} · {label}</b>\n━━━━━━━━━━━━━━━━━━━━"

    try:
        # 1. Download
        logger.info("Job #%d: downloading %s", job_id, url)
        _send_or_edit_telegram(
            chat_id,
            f"{header}\n⬇️ <b>Downloading video...</b>\n<code>{_render_bar(10)}</code> 10%",
            msg_id,
        )
        raw_path, title, source_caption = download_video(url, TMP_DIR, job_id)

        # 2. Re-render with FFmpeg processor
        update_job(job_id, status="processing")
        _send_or_edit_telegram(
            chat_id,
            f"{header}\n⚙️ <b>Processing video...</b>\n<code>{_render_bar(25)}</code> 25%",
            msg_id,
        )
        out_path = TMP_DIR / f"job_{job_id}_ready.mp4"

        last_reported_pct = -20
        last_reported_ts = 0.0

        def _on_progress(pct: int) -> None:
            nonlocal last_reported_pct, last_reported_ts
            now = time.monotonic()
            if pct >= 99 or (pct - last_reported_pct >= 20 and now - last_reported_ts >= 3.0):
                last_reported_pct = pct
                last_reported_ts = now
                overall = 25 + int(pct * 0.55)
                _send_or_edit_telegram(
                    chat_id,
                    f"{header}\n⚙️ <b>Processing video...</b>\n<code>{_render_bar(overall)}</code> {overall}%",
                    msg_id,
                )

        def _on_queue_wait(position: int) -> None:
            _send_or_edit_telegram(
                chat_id,
                f"{header}\n⏳ <b>Waiting in render queue (#{position})...</b>\n<code>{_render_bar(20)}</code> 20%",
                msg_id,
            )

        render_result = asyncio.run(
            process_video_queued(
                raw_path,
                out_path,
                job_id=job_id,
                queue=_render_queue,
                preset=VIDEO_FILTER_PRESET,
                ffmpeg_preset=FFMPEG_PRESET,
                vertical_9_16=VIDEO_VERTICAL_9_16,
                timeout=FFMPEG_TIMEOUT,
                on_progress=_on_progress,
                on_queue_wait=_on_queue_wait,
                update_db=True,
                delete_input=True,
            )
        )
        out_path = render_result.file_path
        raw_path = None

        # 3. Upload
        update_job(job_id, status="uploading")
        _send_or_edit_telegram(
            chat_id,
            f"{header}\n⬆️ <b>Uploading to {html.escape(account.platform.capitalize())}...</b>\n<code>{_render_bar(85)}</code> 85%",
            msg_id,
        )

        if account.platform == "instagram":
            ig_caption = _build_caption(source_caption, account.default_hashtags, max_len=2200)
            remote_id, remote_url = publish_reel(account, out_path, caption=ig_caption)
        elif account.platform == "youtube":
            yt_desc = _build_caption(source_caption, account.default_hashtags, max_len=5000)
            yt_title = title
            if "#shorts" not in yt_title.lower() and len(yt_title) <= 92:
                yt_title = f"{yt_title} #shorts"
            remote_id, remote_url = publish_short(
                account, out_path, title=yt_title, description=yt_desc
            )
        else:
            raise ValueError(f"Unsupported platform: {account.platform}")

        update_job(
            job_id,
            status="published",
            remote_post_id=remote_id,
            remote_url=remote_url,
            error_message="",
        )
        safe_url = html.escape(remote_url)
        _send_or_edit_telegram(
            chat_id,
            f"{header}\n✅ <b>Published!</b>\n<code>{_render_bar(100)}</code> 100%",
            msg_id,
            reply_markup={
                "inline_keyboard": [[{"text": "🔗 View Post", "url": remote_url}]]
            },
        )
        logger.info("Job #%d published: %s", job_id, remote_url)

    except Exception as exc:
        err = str(exc)[:500]
        short_err = html.escape(_friendly_error(err))
        logger.exception("Job #%d failed", job_id)
        update_job(
            job_id,
            status="failed",
            error_message=err,
            increment_retries=True,
        )
        _send_or_edit_telegram(
            chat_id,
            f"{header}\n❌ <b>Upload Failed</b>\n\n<blockquote>{short_err}</blockquote>",
            msg_id,
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": "🔁 Retry", "callback_data": f"retry:{job_id}"},
                        {"text": "🗂 Queue", "callback_data": "nav:queue"},
                    ]
                ]
            },
        )
    finally:
        _cleanup_files(raw_path, out_path)


def main() -> None:
    init_db()
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    logger.info("Worker started (sequential mode, poll=%ds)", POLL_INTERVAL_SEC)
    while True:
        job = claim_next_job()
        if job:
            process_job(job)
        else:
            time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    main()
