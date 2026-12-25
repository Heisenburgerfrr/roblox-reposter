"""Telegram bot controller: URL -> account picker -> SQLite job queue."""

from __future__ import annotations

import logging
import re
import subprocess
import uuid
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import BASE_DIR, get_allowed_user_ids, get_secret, load_accounts
from db import cancel_job, enqueue_jobs_batch, init_db, list_recent_jobs, retry_job

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("roblox-bot")

URL_RE = re.compile(r"https?://\S+")

# Short-lived map of callback token -> URL (avoids Telegram's 64-byte callback_data limit)
PENDING_URLS: dict[str, str] = {}
_GIT_VERSION_CACHE: str | None = None


def _is_allowed(update: Update) -> bool:
    allowed = get_allowed_user_ids()
    user = update.effective_user
    if not allowed or not user:
        return False
    return user.id in allowed


def _get_git_version() -> str:
    global _GIT_VERSION_CACHE
    if _GIT_VERSION_CACHE is not None:
        return _GIT_VERSION_CACHE
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=BASE_DIR,
            text=True,
            timeout=5,
        )
        _GIT_VERSION_CACHE = out.strip()
    except Exception:
        _GIT_VERSION_CACHE = "unknown"
    return _GIT_VERSION_CACHE


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    await update.message.reply_text(
        "Send a video link and pick the target account(s).\n\n"
        "Commands:\n"
        "/accounts - list configured channels\n"
        "/queue - show recent jobs\n"
        "/retry <id> - retry a failed job\n"
        "/cancel <id> - cancel a pending job\n"
        "/version - current git commit\n"
        "/update - pull & restart via update.sh"
    )


async def cmd_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    accounts = load_accounts()
    if not accounts:
        await update.message.reply_text("No accounts configured in accounts.yaml.")
        return
    lines = [f"- `{k}`: {acc.label} ({acc.platform})" for k, acc in accounts.items()]
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def cmd_queue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    jobs = list_recent_jobs(10)
    if not jobs:
        await update.message.reply_text("Queue is empty.")
        return
    lines = []
    for j in jobs:
        extra = f" — {j['remote_url']}" if j.get("remote_url") else ""
        if j.get("status") == "failed" and j.get("error_message"):
            extra = f" — {j['error_message'][:80]}"
        lines.append(f"#{j['id']} [{j['status']}] {j['target_account']}{extra}")
    await update.message.reply_text("\n".join(lines))


async def cmd_retry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /retry <job_id>")
        return
    job_id = int(context.args[0])
    ok = retry_job(job_id)
    await update.message.reply_text(
        f"Job #{job_id} re-queued." if ok else f"Job #{job_id} cannot be retried."
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /cancel <job_id>")
        return
    job_id = int(context.args[0])
    ok = cancel_job(job_id)
    await update.message.reply_text(
        f"Job #{job_id} cancelled." if ok else f"Job #{job_id} cannot be cancelled."
    )


async def cmd_version(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    await update.message.reply_text(f"Current version: `{_get_git_version()}`", parse_mode="Markdown")


async def cmd_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    script = BASE_DIR / "update.sh"
    if not script.exists():
        await update.message.reply_text("update.sh not found.")
        return
    await update.message.reply_text("Running update.sh...")
    try:
        proc = subprocess.Popen(
            ["bash", str(script)],
            cwd=BASE_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        await update.message.reply_text(f"Updater started (PID {proc.pid}). Check /version in ~15s.")
    except Exception as exc:
        await update.message.reply_text(f"Failed to start updater: {exc}")


async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message or not update.message.text:
        return
    match = URL_RE.search(update.message.text)
    if not match:
        await update.message.reply_text("Please send a valid http/https video link.")
        return

    url = match.group(0).strip()
    accounts = load_accounts()
    if not accounts:
        await update.message.reply_text("No accounts configured in accounts.yaml.")
        return

    token = uuid.uuid4().hex[:10]
    PENDING_URLS[token] = url
    if len(PENDING_URLS) > 200:
        oldest_key = next(iter(PENDING_URLS))
        PENDING_URLS.pop(oldest_key, None)

    buttons: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for key, acc in accounts.items():
        row.append(InlineKeyboardButton(acc.label, callback_data=f"pick:{token}:{key}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    footer: list[InlineKeyboardButton] = []
    if len(accounts) > 1:
        footer.append(InlineKeyboardButton("Both / All", callback_data=f"pick:{token}:__all__"))
    footer.append(InlineKeyboardButton("Cancel", callback_data=f"cancel:{token}"))
    buttons.append(footer)

    await update.message.reply_text(
        f"Select target account(s) for:\n{url}",
        reply_markup=InlineKeyboardMarkup(buttons),
        disable_web_page_preview=True,
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not _is_allowed(update):
        if query:
            await query.answer("Unauthorized", show_alert=True)
        return

    await query.answer()
    data = query.data or ""
    if data.startswith("cancel:"):
        token = data.split(":", 1)[1]
        PENDING_URLS.pop(token, None)
        await query.edit_message_text("Cancelled.")
        return

    if not data.startswith("pick:"):
        return

    parts = data.split(":", 2)
    if len(parts) != 3:
        return
    _, token, selection = parts
    url = PENDING_URLS.pop(token, None)
    if not url:
        await query.edit_message_text("This link expired. Please send it again.")
        return

    accounts = load_accounts()
    targets: list[Any]
    if selection == "__all__":
        targets = list(accounts.values())
    elif selection in accounts:
        targets = [accounts[selection]]
    else:
        await query.edit_message_text("Selected account no longer exists.")
        return

    chat_id = query.message.chat_id if query.message else update.effective_user.id
    msg_id = query.message.message_id if query.message else None

    ids = enqueue_jobs_batch(
        telegram_chat_id=chat_id,
        status_msg_id=msg_id,
        source_url=url,
        targets=[(acc.key, acc.platform) for acc in targets],
    )
    job_ids = [f"#{jid} ({acc.label})" for jid, acc in zip(ids, targets)]

    await query.edit_message_text("Queued: " + ", ".join(job_ids))


def main() -> None:
    init_db()
    bot_token = get_secret("TELEGRAM_BOT_TOKEN")
    if not bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set.")

    allowed = get_allowed_user_ids()
    if not allowed:
        logger.warning("ALLOWED_TELEGRAM_USER_IDS is empty; bot will ignore all users.")

    # Warm caches before polling starts
    load_accounts()
    _get_git_version()

    app = (
        Application.builder()
        .token(bot_token)
        .concurrent_updates(True)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("accounts", cmd_accounts))
    app.add_handler(CommandHandler("queue", cmd_queue))
    app.add_handler(CommandHandler("retry", cmd_retry))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("version", cmd_version))
    app.add_handler(CommandHandler("update", cmd_update))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_url))

    logger.info("Bot started (commit %s)", _get_git_version())
    app.run_polling(drop_pending_updates=True, poll_interval=0.0, timeout=30)


if __name__ == "__main__":
    main()
