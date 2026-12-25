"""Sequential single-job worker for low-RAM Azure VM (memoxz, 1 GiB RAM)."""

from __future__ import annotations

import asyncio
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


def _send_or_edit_telegram(chat_id: int, text: str, msg_id: int | None = None) -> None:
    token = _get_bot_token()
    if not token:
        return
    base = f"https://api.telegram.org/bot{token}"
    try:
        if msg_id:
            resp = _TG_SESSION.post(
                f"{base}/editMessageText",
                json={
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
                timeout=15,
            )
            if resp.ok:
                return
        _TG_SESSION.post(
            f"{base}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": True,
            },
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
    try:
        # 1. Download
        logger.info("Job #%d: downloading %s", job_id, url)
        _send_or_edit_telegram(chat_id, f"Job #{job_id} ({account.label}): Downloading...", msg_id)
        raw_path, title = download_video(url, TMP_DIR, job_id)

        # 2. Re-render with studio-grade FFmpeg processor (anti-fingerprint + clean metadata)
        update_job(job_id, status="processing")
        _send_or_edit_telegram(chat_id, f"Job #{job_id} ({account.label}): Processing...", msg_id)
        out_path = TMP_DIR / f"job_{job_id}_ready.mp4"

        last_reported_pct = -20
        last_reported_ts = 0.0

        def _on_progress(pct: int) -> None:
            nonlocal last_reported_pct, last_reported_ts
            now = time.monotonic()
            if pct >= 99 or (pct - last_reported_pct >= 20 and now - last_reported_ts >= 3.0):
                last_reported_pct = pct
                last_reported_ts = now
                _send_or_edit_telegram(
                    chat_id,
                    f"Job #{job_id} ({account.label}): Processing... {pct}%",
                    msg_id,
                )

        def _on_queue_wait(position: int) -> None:
            _send_or_edit_telegram(
                chat_id,
                f"Job #{job_id} ({account.label}): Waiting in render queue (#{position})...",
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
        _send_or_edit_telegram(chat_id, f"Job #{job_id} ({account.label}): Uploading...", msg_id)

        if account.platform == "instagram":
            remote_id, remote_url = publish_reel(account, out_path, caption="")
        elif account.platform == "youtube":
            remote_id, remote_url = publish_short(account, out_path, title=title)
        else:
            raise ValueError(f"Unsupported platform: {account.platform}")

        update_job(
            job_id,
            status="published",
            remote_post_id=remote_id,
            remote_url=remote_url,
            error_message="",
        )
        _send_or_edit_telegram(
            chat_id,
            f"Job #{job_id} ({account.label}) published!\n{remote_url}",
            msg_id,
        )
        logger.info("Job #%d published: %s", job_id, remote_url)

    except Exception as exc:
        err = str(exc)[:500]
        logger.exception("Job #%d failed", job_id)
        update_job(
            job_id,
            status="failed",
            error_message=err,
            increment_retries=True,
        )
        _send_or_edit_telegram(
            chat_id,
            f"Job #{job_id} ({account.label}) failed:\n{err}\n\nRetry with /retry {job_id}",
            msg_id,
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
