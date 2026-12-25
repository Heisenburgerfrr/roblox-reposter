"""Telegram bot controller with native menu, polished UI, and fast cached lookups."""

from __future__ import annotations

import html
import logging
import re
import subprocess
import uuid
from typing import Any

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import BASE_DIR, get_allowed_user_ids, get_secret, load_accounts
from db import (
    cancel_all_active_jobs,
    cancel_job,
    cancel_jobs_by_ids,
    enqueue_jobs_batch,
    init_db,
    list_recent_jobs,
    retry_job,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("roblox-bot")

URL_RE = re.compile(r"https?://\S+")

# Short-lived map of callback token -> URL (avoids Telegram's 64-byte callback_data limit)
PENDING_URLS: dict[str, str] = {}
_GIT_VERSION_CACHE: str | None = None

BOT_COMMANDS = [
    BotCommand("start", "Open dashboard & quick guide"),
    BotCommand("accounts", "View connected IG & YT channels"),
    BotCommand("queue", "Show recent upload jobs"),
    BotCommand("retry", "Retry a failed job (/retry <id>)"),
    BotCommand("cancel", "Cancel a job (/cancel <id>)"),
    BotCommand("cancelall", "Cancel all active/pending jobs"),
    BotCommand("version", "Check deployed version"),
    BotCommand("update", "Pull latest update & restart"),
]

BOT_DESCRIPTION = (
    "Roblox Stories Auto-Publisher\n\n"
    "Send a video link, tap Instagram, YouTube, or Both, "
    "and your Azure VM handles downloading, formatting, and publishing automatically."
)
BOT_SHORT_DESCRIPTION = "Fast Roblox Reels & Shorts auto-uploader for Instagram and YouTube."

STATUS_BADGES = {
    "pending": "⏳",
    "downloading": "⬇️",
    "processing": "⚙️",
    "uploading": "⬆️",
    "published": "✅",
    "failed": "❌",
    "cancelled": "🚫",
}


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


def _platform_icon(platform: str) -> str:
    return "📸" if platform == "instagram" else "▶️" if platform == "youtube" else "📺"


def _dashboard_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📺 Accounts", callback_data="nav:accounts"),
                InlineKeyboardButton("🗂 Queue", callback_data="nav:queue"),
            ],
            [
                InlineKeyboardButton("ℹ️ Version", callback_data="nav:version"),
                InlineKeyboardButton("🔄 Update Bot", callback_data="nav:update"),
            ],
        ]
    )


def _render_dashboard() -> str:
    accounts = load_accounts()
    count = len(accounts)
    ver = html.escape(_get_git_version())
    return (
        "<b>🎮 Roblox Stories</b>\n"
        "Send any TikTok, YouTube, or Instagram link to auto-post it.\n\n"
        f"{count} channels connected · v<code>{ver}</code>"
    )


def _render_accounts() -> str:
    accounts = load_accounts()
    if not accounts:
        return "<b>Connected Accounts</b>\n\nNo accounts configured yet."

    lines = ["<b>Connected Accounts</b>", ""]
    for acc in accounts.values():
        icon = _platform_icon(acc.platform)
        plat = html.escape(acc.platform.capitalize())
        extra = f" ({html.escape(acc.default_privacy)})" if acc.platform == "youtube" else ""
        lines.append(f"{icon} <b>{html.escape(acc.label)}</b> — {plat}{extra}")
    return "\n".join(lines)


def _render_queue() -> str:
    jobs = list_recent_jobs(10)
    if not jobs:
        return "<b>Recent Activity</b>\n\nNothing in queue yet."

    lines = ["<b>Recent Activity</b>", ""]
    for j in jobs:
        status = str(j.get("status", "unknown"))
        badge = STATUS_BADGES.get(status, "•")
        plat = html.escape(str(j.get("platform", "")).capitalize())
        detail = ""
        if status == "published" and j.get("remote_url"):
            url = html.escape(str(j["remote_url"]))
            detail = f' · <a href="{url}">View</a>'
        elif status == "failed":
            detail = " · failed"
        lines.append(f"{badge} {plat} · {html.escape(status)}{detail}")
    return "\n".join(lines)


async def _post_init(app: Application) -> None:
    """Register Telegram native menu button, commands, and bot descriptions once at startup."""
    try:
        await app.bot.set_my_commands(BOT_COMMANDS)
        await app.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        await app.bot.set_my_description(description=BOT_DESCRIPTION)
        await app.bot.set_my_short_description(short_description=BOT_SHORT_DESCRIPTION)
        logger.info("Telegram menu, commands, and descriptions registered.")
    except Exception as exc:
        logger.warning("Could not register Telegram bot metadata: %s", exc)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    await update.message.reply_text(
        _render_dashboard(),
        parse_mode=ParseMode.HTML,
        reply_markup=_dashboard_keyboard(),
    )


async def cmd_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    await update.message.reply_text(
        _render_accounts(),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("⬅️ Back", callback_data="nav:home")]]
        ),
    )


async def cmd_queue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    await update.message.reply_text(
        _render_queue(),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 Refresh", callback_data="nav:queue"),
                    InlineKeyboardButton("⬅️ Back", callback_data="nav:home"),
                ]
            ]
        ),
    )


async def cmd_retry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text(
            "Usage: <code>/retry &lt;job_id&gt;</code>", parse_mode=ParseMode.HTML
        )
        return
    job_id = int(context.args[0])
    ok = retry_job(job_id)
    text = f"🔁 Job <b>#{job_id}</b> re-queued." if ok else f"⚠️ Job <b>#{job_id}</b> cannot be retried."
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text(
            "Usage: <code>/cancel &lt;job_id&gt;</code>\nOr use /cancelall to stop everything.",
            parse_mode=ParseMode.HTML,
        )
        return
    job_id = int(context.args[0])
    ok = cancel_job(job_id)
    text = (
        f"🚫 Cancelled job <b>#{job_id}</b>."
        if ok
        else f"⚠️ Job <b>#{job_id}</b> is already finished or cancelled."
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_cancelall(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    count = cancel_all_active_jobs()
    if count:
        await update.message.reply_text(
            f"🚫 Cancelled <b>{count}</b> active/pending job(s).",
            parse_mode=ParseMode.HTML,
        )
    else:
        await update.message.reply_text("No active or pending jobs to cancel.")


async def cmd_version(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    ver = html.escape(_get_git_version())
    await update.message.reply_text(
        f"ℹ️ Deployed version: <code>{ver}</code>", parse_mode=ParseMode.HTML
    )


def _trigger_updater() -> tuple[bool, str]:
    script = BASE_DIR / "update.sh"
    if not script.exists():
        return False, "⚠️ <code>update.sh</code> not found."
    try:
        proc = subprocess.Popen(
            ["bash", str(script)],
            cwd=BASE_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True, (
            f"🔄 <b>Updater started</b> (PID <code>{proc.pid}</code>).\n"
            "Bot will restart automatically if new commits exist. Check /version in ~15s."
        )
    except Exception as exc:
        return False, f"❌ Failed to start updater: <code>{html.escape(str(exc))}</code>"


async def cmd_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update) or not update.message:
        return
    _, msg = _trigger_updater()
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Immediately queue the link for ALL configured accounts — zero confirmation clicks."""
    if not _is_allowed(update) or not update.message or not update.message.text:
        return
    match = URL_RE.search(update.message.text)
    if not match:
        await update.message.reply_text(
            "🔗 Send a valid <b>YouTube, TikTok, or Instagram</b> video link, or tap <b>Menu</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    url = match.group(0).strip()
    accounts = load_accounts()
    if not accounts:
        await update.message.reply_text(
            "⚠️ No accounts configured in <code>accounts.yaml</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    targets = list(accounts.values())
    chat_id = update.message.chat_id
    names = " · ".join(f"{_platform_icon(a.platform)} {html.escape(a.platform.capitalize())}" for a in targets)

    status_msg = await update.message.reply_text(
        f"⏳ <b>Starting...</b>\n{names}",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )

    enqueue_jobs_batch(
        telegram_chat_id=chat_id,
        status_msg_id=status_msg.message_id,
        source_url=url,
        targets=[(acc.key, acc.platform) for acc in targets],
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not _is_allowed(update):
        if query:
            await query.answer("Unauthorized", show_alert=True)
        return

    await query.answer()
    data = query.data or ""

    # One-tap Cancel button on active/pending job cards
    if data.startswith("cancelgroup:"):
        raw_ids = data.split(":", 1)[1]
        ids = [int(x) for x in raw_ids.split(",") if x.strip().isdigit()]
        count = cancel_jobs_by_ids(ids)
        if count:
            await query.edit_message_text("🚫 <b>Cancelled.</b>", parse_mode=ParseMode.HTML)
        else:
            await query.edit_message_text(
                "Already finished or cancelled.", parse_mode=ParseMode.HTML
            )
        return

    # One-tap Retry button on failed job cards
    if data.startswith("retry:"):
        raw_id = data.split(":", 1)[1]
        if raw_id.isdigit():
            job_id = int(raw_id)
            ok = retry_job(job_id)
            if ok:
                await query.edit_message_text(
                    f"<b>🔁 Job #{job_id} Re-queued</b>\n━━━━━━━━━━━━━━━━━━━━\n⏳ Starting again in a moment...",
                    parse_mode=ParseMode.HTML,
                )
            else:
                await query.edit_message_text(
                    f"⚠️ Job <b>#{job_id}</b> is already queued or cannot be retried.",
                    parse_mode=ParseMode.HTML,
                )
        return

    # Dashboard navigation buttons
    if data.startswith("nav:"):
        action = data.split(":", 1)[1]
        back_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("⬅️ Back", callback_data="nav:home")]]
        )
        if action == "home":
            await query.edit_message_text(
                _render_dashboard(),
                parse_mode=ParseMode.HTML,
                reply_markup=_dashboard_keyboard(),
            )
        elif action == "accounts":
            await query.edit_message_text(
                _render_accounts(),
                parse_mode=ParseMode.HTML,
                reply_markup=back_kb,
            )
        elif action == "queue":
            await query.edit_message_text(
                _render_queue(),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("🔄 Refresh", callback_data="nav:queue"),
                            InlineKeyboardButton("⬅️ Back", callback_data="nav:home"),
                        ]
                    ]
                ),
            )
        elif action == "version":
            ver = html.escape(_get_git_version())
            await query.edit_message_text(
                f"<b>ℹ️ Bot Info</b>\n━━━━━━━━━━━━━━━━━━━━\n• <b>Commit:</b> <code>{ver}</code>\n• <b>Host:</b> Azure VM (<code>memoxz</code>)",
                parse_mode=ParseMode.HTML,
                reply_markup=back_kb,
            )
        elif action == "update":
            _, msg = _trigger_updater()
            await query.edit_message_text(msg, parse_mode=ParseMode.HTML, reply_markup=back_kb)
        return

    if data.startswith("cancel:"):
        token = data.split(":", 1)[1]
        PENDING_URLS.pop(token, None)
        await query.edit_message_text("🚫 Cancelled.")
        return

    if not data.startswith("pick:"):
        return

    parts = data.split(":", 2)
    if len(parts) != 3:
        return
    _, token, selection = parts
    url = PENDING_URLS.pop(token, None)
    if not url:
        await query.edit_message_text("⌛ This link expired. Please send it again.")
        return

    accounts = load_accounts()
    targets: list[Any]
    if selection == "__all__":
        targets = list(accounts.values())
    elif selection in accounts:
        targets = [accounts[selection]]
    else:
        await query.edit_message_text("⚠️ Selected account no longer exists.")
        return

    chat_id = query.message.chat_id if query.message else update.effective_user.id
    msg_id = query.message.message_id if query.message else None

    ids = enqueue_jobs_batch(
        telegram_chat_id=chat_id,
        status_msg_id=msg_id,
        source_url=url,
        targets=[(acc.key, acc.platform) for acc in targets],
    )
    items = [
        f"• {_platform_icon(acc.platform)} <b>#{jid}</b> — {html.escape(acc.label)}"
        for jid, acc in zip(ids, targets)
    ]
    await query.edit_message_text(
        "<b>⏳ Queued for Upload</b>\n" + "\n".join(items),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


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
        .post_init(_post_init)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("accounts", cmd_accounts))
    app.add_handler(CommandHandler("queue", cmd_queue))
    app.add_handler(CommandHandler("retry", cmd_retry))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("cancelall", cmd_cancelall))
    app.add_handler(CommandHandler("version", cmd_version))
    app.add_handler(CommandHandler("update", cmd_update))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_url))

    logger.info("Bot started (commit %s)", _get_git_version())
    app.run_polling(drop_pending_updates=True, poll_interval=0.0, timeout=30)


if __name__ == "__main__":
    main()
