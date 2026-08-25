import asyncio
import io
import itertools
import logging
import os
import re
from dotenv import load_dotenv
import httpx
from keep_alive import start_keep_alive
from PIL import Image
from telegram import (
    InlineQueryResultArticle,
    InlineQueryResultCachedSticker,
    InputTextMessageContent,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

BOT_TOKEN = os.getenv("BOT_EMOJI_TOKEN", "")
DUMP_CHAT_ID = int(os.getenv("DUMP_CHAT_ID", "0"))

EMOJI_CACHE = {}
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
        return EMOJI_CACHE[combo_key]
    if rev_key in EMOJI_CACHE:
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

        if sent_count == 0:
            await update.message.reply_text(
                "No Emoji Kitchen combinations found for this emoji."
            )
        return

    # 2 Emojis -> Direct Merge
    if len(emojis) == 2:
        webp_file = await get_valid_emoji_sticker(emojis[0], emojis[1])
        if webp_file:
            await update.message.reply_sticker(sticker=webp_file)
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

    if not sent_any:
        await update.message.reply_text(
            "Could not find valid combinations for the given emojis."
        )


# --- FAST PARALLEL INLINE QUERY HANDLER ---
async def handle_emoji_inline(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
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

    # Commands
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("about", about_command))

    # Message & Inline Query Handlers
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_emoji_dm)
    )
    app.add_handler(InlineQueryHandler(handle_emoji_inline))

    await app.initialize()
    await app.start()
    await app.updater.start_polling()

    print("🚀 Emoji Merger Bot is running!")
    await asyncio.Event().wait()


if __name__ == "__main__":
    start_keep_alive()
    asyncio.run(main())