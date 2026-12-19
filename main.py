import asyncio
from datetime import datetime, timedelta, timezone
import html
import io
import itertools
import json
import logging
import os
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from dotenv import load_dotenv
import httpx
from keep_alive import start_keep_alive
from PIL import Image
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineQueryResultArticle,
    InlineQueryResultCachedSticker,
    InputTextMessageContent,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

BOT_TOKEN = os.getenv("BOT_EMOJI_TOKEN", "")
DUMP_CHAT_ID = int(os.getenv("DUMP_CHAT_ID", "0") or "0")
BACKUP_CHANNEL_ID = int(
    os.getenv("BACKUP_CHANNEL_ID") or os.getenv("DUMP_CHAT_ID") or "-1004221944434"
)
ADMIN_ID = int(os.getenv("ADMIN_ID", "8082384129") or "8082384129")

STATE_FILE = "emojimergerbot_state.json"
BACKUP_FILE = "emojimergerbot_backup.json"
INDEX_FILE = "all_bots_db_index.json"

try:
    IST_TZ = ZoneInfo("Asia/Kolkata")
except (ZoneInfoNotFoundError, Exception):
    IST_TZ = timezone(timedelta(hours=5, minutes=30))


def get_ist_now() -> str:
    """Return current IST timestamp formatted as YYYY-MM-DD HH:MM:SS AM/PM IST."""
    return datetime.now(IST_TZ).strftime("%Y-%m-%d %I:%M:%S %p IST")


EMOJI_CACHE: dict[str, str] = {}
BOT_STATE: dict = {
    "meta": {
        "bot_username": "emojimergerbot",
        "last_backup_ist": None,
        "backup_msg_id": None,
        "index_msg_id": None,
    },
    "metrics": {
        "total_actions": 0,
        "total_dm_merges": 0,
        "total_inline_queries": 0,
        "total_stickers_generated": 0,
        "cache_hits": 0,
    },
    "users": {},
    "activity_logs": [],
}

BACKUP_DEBOUNCE_SECONDS = 300  # 5 minutes (300000ms)
_backup_lock = asyncio.Lock()
_is_backing_up = False
_backup_debounce_task: asyncio.Task | None = None
http_client = httpx.AsyncClient(timeout=8.0)

# Comprehensive Emoji Regex (Handles BMP + SMP + Variation Selectors)
EMOJI_REGEX = re.compile(
    r"(\ud83d[\ude00-\ude4f]|[\u2600-\u27bf]|[\ud83c-\ud83e][\ud000-\udfff]|\u2764\ufe0f|\u2764|\u2728|\u2b50)",
    flags=re.UNICODE,
)

SUGGESTION_PALETTE = [
    "✨",
    "❤️",
    "🔥",
    "👻",
    "⭐",
    "💀",
    "🥺",
    "😎",
    "😭",
    "🎉",
    "💐",
]


# --- PERSISTENCE, BACKUP & RESTORE ---
def save_local_json(path: str, data: dict) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Failed saving local JSON {path}: {e}")


def load_local_json(path: str) -> dict | None:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logging.error(f"Failed loading local JSON {path}: {e}")
        return None


async def download_json_by_file_id(bot, file_id: str) -> dict | None:
    try:
        tg_file = await bot.get_file(file_id)
        raw = await tg_file.download_as_bytearray()
        return json.loads(raw.decode("utf-8"))
    except Exception as e:
        logging.warning(f"Could not download JSON for file_id {file_id}: {e}")
        return None


async def download_json_by_message_id(
    bot, chat_id: int, message_id: int
) -> dict | None:
    """Forwards a message briefly to read its attached JSON document, then deletes the forward."""
    fwd_msg = None
    try:
        fwd_msg = await bot.forward_message(
            chat_id=chat_id,
            from_chat_id=chat_id,
            message_id=message_id,
            disable_notification=True,
        )
        if fwd_msg.document:
            return await download_json_by_file_id(bot, fwd_msg.document.file_id)
        return None
    except Exception as e:
        logging.warning(
            f"Could not forward/download JSON from message {message_id}: {e}"
        )
        return None
    finally:
        if fwd_msg:
            try:
                await bot.delete_message(
                    chat_id=chat_id, message_id=fwd_msg.message_id
                )
            except Exception:
                pass


def _hydrate_from_payload(data: dict) -> bool:
    if not isinstance(data, dict):
        return False

    state_data = data.get("state") if "state" in data else data
    if not isinstance(state_data, dict):
        return False

    if isinstance(state_data.get("meta"), dict):
        BOT_STATE["meta"].update(state_data["meta"])
    if isinstance(state_data.get("metrics"), dict):
        for k in BOT_STATE["metrics"]:
            if k in state_data["metrics"]:
                BOT_STATE["metrics"][k] = int(state_data["metrics"][k])
    if isinstance(state_data.get("users"), dict):
        BOT_STATE["users"] = state_data["users"]
    if isinstance(state_data.get("activity_logs"), list):
        BOT_STATE["activity_logs"] = state_data["activity_logs"][-1000:]

    if isinstance(data.get("emoji_cache"), dict):
        EMOJI_CACHE.update(data["emoji_cache"])

    return True


def _get_index_entry(index_data: dict) -> dict | None:
    if not isinstance(index_data, dict):
        return None
    bots_map = index_data.get("bots")
    if isinstance(bots_map, dict) and isinstance(bots_map.get("emojimergerbot"), dict):
        return bots_map["emojimergerbot"]
    if isinstance(index_data.get("emojimergerbot"), dict):
        return index_data["emojimergerbot"]
    return None


async def perform_backup(bot) -> int | None:
    """Safely backs up BOT_STATE and EMOJI_CACHE to BACKUP_CHANNEL_ID using shared index."""
    global _is_backing_up
    if _is_backing_up or _backup_lock.locked():
        logging.info("Backup already in progress; skipping overlapping run.")
        return None

    async with _backup_lock:
        _is_backing_up = True
        try:
            now_ist = get_ist_now()
            BOT_STATE["meta"]["last_backup_ist"] = now_ist

            payload = {
                "bot": "emojimergerbot",
                "exported_at_ist": now_ist,
                "state": BOT_STATE,
                "emoji_cache": EMOJI_CACHE,
            }
            save_local_json(BACKUP_FILE, payload)

            backup_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode(
                "utf-8"
            )
            backup_bio = io.BytesIO(backup_bytes)
            backup_bio.name = BACKUP_FILE

            # 1. Upload emojimergerbot_backup.json to BACKUP_CHANNEL_ID
            sent_backup = await bot.send_document(
                chat_id=BACKUP_CHANNEL_ID,
                document=backup_bio,
                caption=f"#emojimergerbot_db | {now_ist}",
                disable_notification=True,
            )
            new_backup_msg_id = sent_backup.message_id
            new_backup_file_id = sent_backup.document.file_id

            # 2. Re-fetch chat.pinned_message right before writing index to avoid overwriting other bots
            chat = await bot.get_chat(BACKUP_CHANNEL_ID)
            pinned = chat.pinned_message
            index_data: dict = {}
            old_pinned_index_msg_id: int | None = None

            if (
                pinned
                and pinned.document
                and pinned.document.file_name == INDEX_FILE
            ):
                old_pinned_index_msg_id = pinned.message_id
                fetched_index = await download_json_by_file_id(
                    bot, pinned.document.file_id
                )
                if isinstance(fetched_index, dict):
                    index_data = fetched_index
            elif BOT_STATE["meta"].get("index_msg_id"):
                fetched_index = await download_json_by_message_id(
                    bot, BACKUP_CHANNEL_ID, BOT_STATE["meta"]["index_msg_id"]
                )
                if isinstance(fetched_index, dict):
                    index_data = fetched_index
            else:
                local_index = load_local_json(INDEX_FILE)
                if isinstance(local_index, dict):
                    index_data = local_index

            # 3. Delete ONLY @emojimergerbot's previous backup message_id
            prev_entry = _get_index_entry(index_data)
            old_backup_msg_id = (
                prev_entry.get("message_id") if prev_entry else None
            ) or BOT_STATE["meta"].get("backup_msg_id")

            if old_backup_msg_id and old_backup_msg_id != new_backup_msg_id:
                try:
                    await bot.delete_message(
                        chat_id=BACKUP_CHANNEL_ID, message_id=old_backup_msg_id
                    )
                except Exception as del_err:
                    logging.warning(
                        f"Could not delete old backup msg {old_backup_msg_id}: {del_err}"
                    )

            # 4. Merge emojimergerbot entry into index_data, upload & pin silently, delete old index
            BOT_STATE["meta"]["backup_msg_id"] = new_backup_msg_id
            new_entry = {
                "message_id": new_backup_msg_id,
                "file_id": new_backup_file_id,
                "filename": BACKUP_FILE,
                "updated_at": now_ist,
                "updated_at_ist": now_ist,
            }
            if isinstance(index_data.get("bots"), dict):
                index_data["bots"]["emojimergerbot"] = new_entry
            else:
                index_data["emojimergerbot"] = new_entry
            save_local_json(INDEX_FILE, index_data)

            index_bytes = json.dumps(
                index_data, ensure_ascii=False, indent=2
            ).encode("utf-8")
            index_bio = io.BytesIO(index_bytes)
            index_bio.name = INDEX_FILE

            sent_index = await bot.send_document(
                chat_id=BACKUP_CHANNEL_ID,
                document=index_bio,
                caption=f"#all_bots_db_index | {now_ist}",
                disable_notification=True,
            )

            await bot.pin_chat_message(
                chat_id=BACKUP_CHANNEL_ID,
                message_id=sent_index.message_id,
                disable_notification=True,
            )

            if (
                old_pinned_index_msg_id
                and old_pinned_index_msg_id != sent_index.message_id
            ):
                try:
                    await bot.delete_message(
                        chat_id=BACKUP_CHANNEL_ID,
                        message_id=old_pinned_index_msg_id,
                    )
                except Exception as del_err:
                    logging.warning(
                        f"Could not delete old index msg {old_pinned_index_msg_id}: {del_err}"
                    )

            BOT_STATE["meta"]["index_msg_id"] = sent_index.message_id
            save_local_json(STATE_FILE, BOT_STATE)
            logging.info(
                f"Backup completed at {now_ist} (msg_id={new_backup_msg_id})"
            )
            return new_backup_msg_id
        except Exception as e:
            logging.error(f"Backup failed: {e}")
            save_local_json(STATE_FILE, BOT_STATE)
            return None
        finally:
            _is_backing_up = False


async def _debounced_backup_worker(bot) -> None:
    try:
        await asyncio.sleep(BACKUP_DEBOUNCE_SECONDS)
        await perform_backup(bot)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logging.error(f"Debounced backup error: {e}")


def schedule_debounced_backup(bot) -> None:
    global _backup_debounce_task
    if _backup_debounce_task and not _backup_debounce_task.done():
        _backup_debounce_task.cancel()
    _backup_debounce_task = asyncio.create_task(_debounced_backup_worker(bot))


async def restore_on_startup(bot) -> None:
    """Restores BOT_STATE and EMOJI_CACHE from BACKUP_CHANNEL_ID or local fallback."""
    restored = False
    try:
        chat = await bot.get_chat(BACKUP_CHANNEL_ID)
        pinned = chat.pinned_message

        if (
            pinned
            and pinned.document
            and pinned.document.file_name == INDEX_FILE
        ):
            index_data = await download_json_by_file_id(
                bot, pinned.document.file_id
            )
            if isinstance(index_data, dict):
                save_local_json(INDEX_FILE, index_data)
                entry = _get_index_entry(index_data)
                if isinstance(entry, dict):
                    payload = None
                    if entry.get("file_id"):
                        payload = await download_json_by_file_id(
                            bot, entry["file_id"]
                        )
                    if not payload and entry.get("message_id"):
                        payload = await download_json_by_message_id(
                            bot, BACKUP_CHANNEL_ID, entry["message_id"]
                        )
                    if payload and _hydrate_from_payload(payload):
                        BOT_STATE["meta"]["index_msg_id"] = pinned.message_id
                        save_local_json(BACKUP_FILE, payload)
                        save_local_json(STATE_FILE, BOT_STATE)
                        restored = True

        elif pinned and pinned.document and (
            pinned.document.file_name == BACKUP_FILE
            or (pinned.caption and "#emojimergerbot_db" in pinned.caption)
        ):
            payload = await download_json_by_file_id(
                bot, pinned.document.file_id
            )
            if payload and _hydrate_from_payload(payload):
                save_local_json(BACKUP_FILE, payload)
                save_local_json(STATE_FILE, BOT_STATE)
                restored = True
    except Exception as e:
        logging.warning(f"Remote restore check failed: {e}")

    if not restored:
        local_backup = load_local_json(BACKUP_FILE)
        if local_backup and _hydrate_from_payload(local_backup):
            restored = True
        else:
            local_state = load_local_json(STATE_FILE)
            if local_state and _hydrate_from_payload(local_state):
                restored = True

    logging.info(
        f"Startup restore ({'ok' if restored else 'fresh'}): "
        f"{len(BOT_STATE['users'])} users, "
        f"{len(EMOJI_CACHE)} cached emojis, "
        f"last backup: {BOT_STATE['meta'].get('last_backup_ist')}"
    )


# --- PASSIVE ACTIVITY TRACKING MIDDLEWARE ---
async def track_user_activity(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    # CRITICAL Loop-Breaker Guards (exit before logging or scheduling backup)
    if update.effective_chat and str(update.effective_chat.id) == str(BACKUP_CHANNEL_ID):
        return
    if update.channel_post or update.edited_channel_post:
        return
    if update.effective_chat and update.effective_chat.type == "channel":
        return
    user = update.effective_user
    if not user or user.is_bot:
        return
    if update.effective_message and update.effective_message.pinned_message:
        return

    now_ist = get_ist_now()
    event_type = "other"
    detail = "Update"

    if update.inline_query:
        event_type = "inline_query"
        q = (update.inline_query.query or "").strip()
        detail = f"Inline: {q[:60]}" if q else "Inline: (empty)"
    elif update.callback_query:
        event_type = "callback_query"
        data = update.callback_query.data or ""
        detail = f"Callback: {data[:60]}"
    elif update.effective_message:
        msg = update.effective_message
        text = (msg.text or "").strip()
        if text.startswith("/"):
            event_type = "command"
            detail = text.split()[0][:60]
        elif text:
            event_type = "text_dm"
            detail = f"DM: {text[:60]}"
        else:
            event_type = "media"
            if msg.sticker:
                detail = "Media: sticker"
            elif msg.photo:
                detail = "Media: photo"
            elif msg.document:
                detail = "Media: document"
            else:
                detail = "Media: other"

    uid_key = str(user.id)
    existing = BOT_STATE["users"].get(uid_key)
    if existing:
        existing["first_name"] = user.first_name or existing.get("first_name", "User")
        existing["username"] = user.username
        existing["last_active"] = now_ist
        existing["total_actions"] = existing.get("total_actions", 0) + 1
    else:
        BOT_STATE["users"][uid_key] = {
            "user_id": user.id,
            "first_name": user.first_name or "User",
            "username": user.username,
            "joined_at": now_ist,
            "last_active": now_ist,
            "total_actions": 1,
        }

    BOT_STATE["metrics"]["total_actions"] += 1
    BOT_STATE["activity_logs"].append(
        {
            "timestamp": now_ist,
            "user_id": user.id,
            "username": user.username,
            "first_name": user.first_name or "User",
            "event_type": event_type,
            "detail": detail,
        }
    )
    BOT_STATE["activity_logs"] = BOT_STATE["activity_logs"][-1000:]

    schedule_debounced_backup(context.bot)


def extract_emojis(text: str):
    """Extracts all emojis including hearts, stars, and symbols."""
    # Match standard supplementary characters and common BMP emoji ranges
    extended_pattern = re.compile(
        r"[\U00010000-\U0010ffff]|[\u2600-\u27ff]|[\u2300-\u23ff]|[\u2b50\u2b55\u200d\ufe0f]"
    )
    raw_matches = extended_pattern.findall(text)
    # Clean out stray invisible variation selectors
    cleaned = [c for c in raw_matches if c not in ("\ufe0f", "\u200d", " ")]
    return cleaned


def get_merged_emoji_url(e1: str, e2: str) -> str:
    return f"https://emojik.vercel.app/s/{e1}_{e2}?size=512"


async def fetch_and_convert_emoji_to_webp(img_url: str) -> io.BytesIO | None:
    """Downloads image, checks for invalid dummy graphics, and converts to WEBP."""
    try:
        res = await http_client.get(img_url)
        if res.status_code == 200:
            content = res.content
            # The API returns a very specific small byte length or text for 'NOT FOUND'
            if b"NOT FOUND" in content or len(content) < 1200:
                return None

            img = Image.open(io.BytesIO(content)).convert("RGBA")

            bio = io.BytesIO()
            bio.name = "sticker.webp"
            img.save(bio, "WEBP", quality=90)
            bio.seek(0)
            return bio
        return None
    except Exception as e:
        logging.error(f"Error fetching emoji graphic: {e}")
        return None


async def get_valid_emoji_sticker(e1: str, e2: str) -> io.BytesIO | None:
    """Attempts direct blend followed by reversed blend."""
    # Direct attempt
    url1 = get_merged_emoji_url(e1, e2)
    webp = await fetch_and_convert_emoji_to_webp(url1)
    if webp:
        return webp

    # Reverse attempt
    url2 = get_merged_emoji_url(e2, e1)
    webp_rev = await fetch_and_convert_emoji_to_webp(url2)
    if webp_rev:
        return webp_rev

    return None


async def get_or_cache_sticker_file_id(
    context: ContextTypes.DEFAULT_TYPE, e1: str, e2: str
) -> str | None:
    """Safely retrieves cached Telegram sticker file_id or dumps and caches."""
    combo_key = f"{e1}_{e2}"
    rev_key = f"{e2}_{e1}"

    if combo_key in EMOJI_CACHE:
        BOT_STATE["metrics"]["cache_hits"] += 1
        return EMOJI_CACHE[combo_key]
    if rev_key in EMOJI_CACHE:
        BOT_STATE["metrics"]["cache_hits"] += 1
        return EMOJI_CACHE[rev_key]

    webp_file = await get_valid_emoji_sticker(e1, e2)
    if not webp_file:
        return None

    try:
        sent_msg = await context.bot.send_sticker(
            chat_id=DUMP_CHAT_ID, sticker=webp_file
        )
        file_id = sent_msg.sticker.file_id
        EMOJI_CACHE[combo_key] = file_id
        EMOJI_CACHE[rev_key] = file_id
        BOT_STATE["metrics"]["total_stickers_generated"] += 1
        schedule_debounced_backup(context.bot)

        # Delete message to keep dump chat clean
        await context.bot.delete_message(
            chat_id=DUMP_CHAT_ID, message_id=sent_msg.message_id
        )
        return file_id
    except Exception as err:
        logging.error(f"Dump channel caching error ({e1}+{e2}): {err}")
        return None


# --- COMMAND HANDLERS ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "👋 <b>Welcome!</b>\n\n"
        "• Send <b>1 emoji</b> for blend suggestions.\n"
        "• Send <b>2 emojis</b> for an instant merged sticker.\n"
        "• Send <b>3+ emojis</b> to merge multiple combinations at once!\n\n"
        "You can also use inline mode: <code>@emojimergerbot &lt;emojis&gt;</code>\n\n"
        '🔗 <b>Developer:</b> <a href="https://t.me/souldumpp">@souldumpp</a>'
    )
    await update.message.reply_text(
        text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "🛠 <b>How to use this bot:</b>\n\n"
        "1. <b>Single Emoji:</b> Send 1 emoji (e.g., 🐸) to preview recommended mixes.\n"
        "2. <b>Direct Merge:</b> Send 2 emojis (e.g., 🐱 🚀) for a direct sticker.\n"
        "3. <b>Multi-Merge:</b> Send 3+ emojis (e.g., 🐱 🐶 🦊) to batch merge.\n"
        "4. <b>Inline:</b> Type <code>@emojimergerbot &lt;emojis&gt;</code> in any chat.\n\n"
        '💬 <b>Support / Contact:</b> <a href="https://t.me/souldumpp">Click Here</a>'
    )
    await update.message.reply_text(
        text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


async def about_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "ℹ️ <b>About This Bot</b>\n\n"
        "• <b>Purpose:</b> Merges emojis into transparent WEBP stickers on the fly.\n"
        "• <b>Engine:</b> Powered by Google Emoji Kitchen.\n"
        '• <b>Developer / Channel:</b> <a href="https://t.me/souldumpp">@souldumpp</a>'
    )
    await update.message.reply_text(
        text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


# --- HIDDEN ADMIN COMMANDS ---
def _is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(ADMIN_ID and user and user.id == ADMIN_ID)


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return

    m = BOT_STATE["metrics"]
    last_backup = BOT_STATE["meta"].get("last_backup_ist") or "Never"
    recent_logs = BOT_STATE["activity_logs"][-10:]

    if recent_logs:
        log_lines = []
        for entry in recent_logs:
            ts = html.escape(str(entry.get("timestamp", "")))
            fname = html.escape(str(entry.get("first_name", "User")))
            uname = entry.get("username")
            uname_str = f"@{html.escape(uname)}" if uname else "no_username"
            uid = entry.get("user_id", "")
            detail = html.escape(str(entry.get("detail", "")))
            log_lines.append(
                f"• [{ts}] {fname} ({uname_str} | <code>{uid}</code>): {detail}"
            )
        logs_block = "\n".join(log_lines)
    else:
        logs_block = "• No activity recorded yet."

    text = (
        "📊 <b>Emoji Merger Bot Analytics</b>\n\n"
        f"👥 <b>Total Unique Users:</b> <code>{len(BOT_STATE['users'])}</code>\n"
        f"⚡ <b>Total Actions:</b> <code>{m['total_actions']}</code>\n"
        f"💬 <b>DM Merges:</b> <code>{m['total_dm_merges']}</code>\n"
        f"🔎 <b>Inline Queries:</b> <code>{m['total_inline_queries']}</code>\n"
        f"🎨 <b>Stickers Generated:</b> <code>{m['total_stickers_generated']}</code>\n"
        f"🚀 <b>Cache Hits:</b> <code>{m['cache_hits']}</code>\n"
        f"🗂 <b>Active EMOJI_CACHE Size:</b> <code>{len(EMOJI_CACHE)}</code>\n"
        f"💾 <b>Last Backup (IST):</b> <code>{html.escape(str(last_backup))}</code>\n\n"
        f"🕒 <b>Last 10 User Actions:</b>\n{logs_block}"
    )
    await update.message.reply_text(
        text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return

    msg = update.effective_message
    raw_text = msg.text or ""
    parts = raw_text.split(None, 1)
    broadcast_text = parts[1].strip() if len(parts) > 1 else ""
    reply_msg = msg.reply_to_message

    if not broadcast_text and not reply_msg:
        await msg.reply_text(
            "Usage: <code>/broadcast &lt;message&gt;</code> or reply to a message with <code>/broadcast</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    user_ids = list(BOT_STATE["users"].keys())
    delivered = 0
    failed = 0

    for uid_str in user_ids:
        try:
            uid = int(uid_str)
        except ValueError:
            failed += 1
            continue

        for attempt in range(2):
            try:
                if broadcast_text:
                    await context.bot.send_message(
                        chat_id=uid,
                        text=broadcast_text,
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await context.bot.copy_message(
                        chat_id=uid,
                        from_chat_id=reply_msg.chat_id,
                        message_id=reply_msg.message_id,
                    )
                delivered += 1
                break
            except RetryAfter as e:
                if attempt == 0:
                    await asyncio.sleep(float(e.retry_after) + 0.5)
                    continue
                failed += 1
            except (Forbidden, BadRequest):
                failed += 1
                break
            except Exception as e:
                logging.warning(f"Broadcast error for {uid}: {e}")
                failed += 1
                break

        await asyncio.sleep(0.05)

    await msg.reply_text(
        f"📣 <b>Broadcast Complete</b>\n"
        f"Delivered: <code>{delivered}</code> | Failed/Blocked: <code>{failed}</code> | Time: <code>{get_ist_now()}</code>",
        parse_mode=ParseMode.HTML,
    )


async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return

    global _backup_debounce_task
    if _backup_debounce_task and not _backup_debounce_task.done():
        _backup_debounce_task.cancel()

    msg_id = await perform_backup(context.bot)
    now_ist = get_ist_now()
    if msg_id:
        await update.message.reply_text(
            f"✅ <b>Backup Complete</b>\n"
            f"Channel: <code>{BACKUP_CHANNEL_ID}</code>\n"
            f"Message ID: <code>{msg_id}</code>\n"
            f"Time: <code>{now_ist}</code>",
            parse_mode=ParseMode.HTML,
        )
    else:
        await update.message.reply_text(
            f"❌ Backup failed at <code>{now_ist}</code>. Check logs.",
            parse_mode=ParseMode.HTML,
        )


async def restore_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return

    if not context.args:
        await update.message.reply_text(
            "Usage: <code>/restore &lt;message_id&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        target_msg_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text(
            "Invalid message ID. Usage: <code>/restore &lt;message_id&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    payload = await download_json_by_message_id(
        context.bot, BACKUP_CHANNEL_ID, target_msg_id
    )
    if payload and _hydrate_from_payload(payload):
        save_local_json(STATE_FILE, BOT_STATE)
        now_ist = get_ist_now()
        await update.message.reply_text(
            f"✅ <b>Restore Complete</b>\n"
            f"Source Message ID: <code>{target_msg_id}</code>\n"
            f"Users: <code>{len(BOT_STATE['users'])}</code> | Cache: <code>{len(EMOJI_CACHE)}</code>\n"
            f"Time: <code>{now_ist}</code>",
            parse_mode=ParseMode.HTML,
        )
    else:
        await update.message.reply_text(
            f"❌ Could not restore valid JSON backup from message <code>{target_msg_id}</code>.",
            parse_mode=ParseMode.HTML,
        )


# --- DIRECT MESSAGE HANDLER ---
async def handle_emoji_dm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    emojis = extract_emojis(update.message.text or "")
    if not emojis:
        await update.message.reply_text("Please send one or more valid emojis!")
        return

    # 1 Emoji -> Suggest top blends
    if len(emojis) == 1:
        base_emoji = emojis[0]
        candidates = [base_emoji] + SUGGESTION_PALETTE

        # Fetch in parallel
        tasks = [get_valid_emoji_sticker(base_emoji, c) for c in candidates]
        results = await asyncio.gather(*tasks)

        sent_count = 0
        for webp_file in results:
            if webp_file and sent_count < 6:
                await update.message.reply_sticker(sticker=webp_file)
                sent_count += 1
                BOT_STATE["metrics"]["total_stickers_generated"] += 1

        if sent_count > 0:
            BOT_STATE["metrics"]["total_dm_merges"] += 1
        else:
            await update.message.reply_text(
                "No Emoji Kitchen combinations found for this emoji."
            )
        return

    # 2 Emojis -> Direct Merge
    if len(emojis) == 2:
        webp_file = await get_valid_emoji_sticker(emojis[0], emojis[1])
        if webp_file:
            await update.message.reply_sticker(sticker=webp_file)
            BOT_STATE["metrics"]["total_dm_merges"] += 1
            BOT_STATE["metrics"]["total_stickers_generated"] += 1
        else:
            await update.message.reply_text(
                f"Sorry, {emojis[0]} + {emojis[1]} isn't supported by Google Emoji Kitchen yet!"
            )
        return

    # 3+ Emojis -> Multi-combo Batch
    pairs = list(itertools.combinations(emojis, 2))[:8]
    tasks = [get_valid_emoji_sticker(e1, e2) for e1, e2 in pairs]
    results = await asyncio.gather(*tasks)

    sent_any = False
    for webp_file in results:
        if webp_file:
            await update.message.reply_sticker(sticker=webp_file)
            sent_any = True
            BOT_STATE["metrics"]["total_stickers_generated"] += 1

    if sent_any:
        BOT_STATE["metrics"]["total_dm_merges"] += 1
    else:
        await update.message.reply_text(
            "Could not find valid combinations for the given emojis."
        )


# --- FAST PARALLEL INLINE QUERY HANDLER ---
async def handle_emoji_inline(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    BOT_STATE["metrics"]["total_inline_queries"] += 1
    query = update.inline_query.query.strip()
    emojis = extract_emojis(query)
    results = []

    if not emojis:
        results.append(
            InlineQueryResultArticle(
                id="inline_prompt",
                title="Type an emoji to merge",
                description="Example: @emojimergerbot 😂❤️ or @emojimergerbot 🐸",
                thumbnail_url="https://cdn-icons-png.flaticon.com/512/463/463612.png",
                input_message_content=InputTextMessageContent(
                    "Try typing <code>@emojimergerbot 🐱🚀</code> to blend emojis!",
                    parse_mode=ParseMode.HTML,
                ),
            )
        )
        await update.inline_query.answer(
            results, cache_time=5, is_personal=True
        )
        return

    # 1 Emoji Input: Parallel fetch suggestion palette
    if len(emojis) == 1:
        base_emoji = emojis[0]
        palette = [base_emoji] + SUGGESTION_PALETTE
        tasks = [
            get_or_cache_sticker_file_id(context, base_emoji, companion)
            for companion in palette
        ]
        file_ids = await asyncio.gather(*tasks)

        for companion, file_id in zip(palette, file_ids):
            if file_id:
                results.append(
                    InlineQueryResultCachedSticker(
                        id=f"sug_{hash(f'{base_emoji}_{companion}')}",
                        sticker_file_id=file_id,
                    )
                )

    # 2 Emojis Input: Primary blend + self merges + related blends
    elif len(emojis) == 2:
        e1, e2 = emojis[0], emojis[1]
        pair_candidates = [(e1, e2), (e1, e1), (e2, e2)]
        for extra in ["✨", "🔥", "❤️", "💀", "👻"]:
            if extra not in (e1, e2):
                pair_candidates.append((e1, extra))

        tasks = [
            get_or_cache_sticker_file_id(context, p1, p2)
            for p1, p2 in pair_candidates
        ]
        file_ids = await asyncio.gather(*tasks)

        seen_ids = set()
        for (p1, p2), file_id in zip(pair_candidates, file_ids):
            if file_id and file_id not in seen_ids:
                seen_ids.add(file_id)
                results.append(
                    InlineQueryResultCachedSticker(
                        id=f"pair_{hash(f'{p1}_{p2}')}",
                        sticker_file_id=file_id,
                    )
                )

    # 3+ Emojis Input: Parallel batch merge
    else:
        pairs = list(itertools.combinations(emojis, 2))[:12]
        tasks = [
            get_or_cache_sticker_file_id(context, e1, e2) for e1, e2 in pairs
        ]
        file_ids = await asyncio.gather(*tasks)

        seen_ids = set()
        for (e1, e2), file_id in zip(pairs, file_ids):
            if file_id and file_id not in seen_ids:
                seen_ids.add(file_id)
                results.append(
                    InlineQueryResultCachedSticker(
                        id=f"multi_{hash(f'{e1}_{e2}')}",
                        sticker_file_id=file_id,
                    )
                )

    # Fallback card if zero blends exist
    if not results:
        results.append(
            InlineQueryResultArticle(
                id="no_results",
                title="No Combinations Available",
                description="Google Emoji Kitchen does not have artwork for this combo.",
                thumbnail_url="https://cdn-icons-png.flaticon.com/512/463/463612.png",
                input_message_content=InputTextMessageContent(
                    f"⚠️ No Emoji Kitchen combinations found for: {' '.join(emojis)}"
                ),
            )
        )

    await update.inline_query.answer(results, cache_time=10, is_personal=True)


async def main():
    app = Application.builder().token(BOT_TOKEN).build()

    # Passive activity tracking middleware (runs before all handlers)
    app.add_handler(TypeHandler(Update, track_user_activity), group=-1)

    # Public Commands
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("about", about_command))

    # Hidden Admin Commands
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("broadcast", broadcast_command))
    app.add_handler(CommandHandler("backup", backup_command))
    app.add_handler(CommandHandler("restore", restore_command))

    # Message & Inline Query Handlers
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_emoji_dm)
    )
    app.add_handler(InlineQueryHandler(handle_emoji_inline))

    await app.initialize()

    # Register scoped command menus
    await app.bot.set_my_commands(
        [
            BotCommand("start", "Start the bot & see usage"),
            BotCommand("help", "How to merge emojis"),
            BotCommand("about", "About Emoji Merger Bot"),
        ],
        scope=BotCommandScopeDefault(),
    )
    if ADMIN_ID != 0:
        await app.bot.set_my_commands(
            [
                BotCommand("start", "Start the bot & see usage"),
                BotCommand("help", "How to merge emojis"),
                BotCommand("about", "About Emoji Merger Bot"),
                BotCommand("stats", "View bot analytics & logs"),
                BotCommand("broadcast", "Broadcast message to all users"),
                BotCommand("backup", "Force immediate JSON backup"),
                BotCommand("restore", "Restore backup by message ID"),
            ],
            scope=BotCommandScopeChat(chat_id=ADMIN_ID),
        )

    await restore_on_startup(app.bot)

    await app.start()
    await app.updater.start_polling()

    print("🚀 Emoji Merger Bot is running!")
    await asyncio.Event().wait()


if __name__ == "__main__":
    start_keep_alive()
    asyncio.run(main())