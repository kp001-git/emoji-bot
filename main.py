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
http_client = httpx.AsyncClient(timeout=10.0)

# Popular companion emojis used to generate suggestions when only 1 emoji is passed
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
    """Extracts all unicode emojis from a string."""
    return re.findall(r"[\U00010000-\U0010ffff]", text)


def get_merged_emoji_url(e1: str, e2: str) -> str:
    return f"https://emojik.vercel.app/s/{e1}_{e2}?size=512"


async def fetch_and_convert_emoji_to_webp(img_url: str) -> io.BytesIO | None:
    """Downloads image and converts it into a transparent WEBP sticker buffer."""
    try:
        res = await http_client.get(img_url)
        if res.status_code == 200:
            img = Image.open(io.BytesIO(res.content)).convert("RGBA")
            bio = io.BytesIO()
            bio.name = "sticker.webp"
            img.save(bio, "WEBP")
            bio.seek(0)
            return bio
        return None
    except Exception as e:
        logging.error(f"Error downloading emoji artwork: {e}")
        return None


async def get_valid_emoji_sticker(e1: str, e2: str) -> io.BytesIO | None:
    """Attempts direct and reversed emoji combinations."""
    url1 = get_merged_emoji_url(e1, e2)
    webp = await fetch_and_convert_emoji_to_webp(url1)
    if webp:
        return webp

    # Fallback to reversed order
    url2 = get_merged_emoji_url(e2, e1)
    webp_rev = await fetch_and_convert_emoji_to_webp(url2)
    if webp_rev:
        return webp_rev

    return None


async def get_or_cache_sticker_file_id(
    context: ContextTypes.DEFAULT_TYPE, e1: str, e2: str
) -> str | None:
    """Gets cached Telegram file_id or uploads to Dump Channel to generate one."""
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

        # Clean up dump chat immediately
        await context.bot.delete_message(
            chat_id=DUMP_CHAT_ID, message_id=sent_msg.message_id
        )
        return file_id
    except Exception as err:
        logging.error(f"Dump channel caching error for {e1}+{e2}: {err}")
        return None


# --- COMMAND HANDLERS ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "👋 <b>Welcome to Emoji Merger Bot!</b>\n\n"
        "• Send <b>1 emoji</b> for automatic blend suggestions.\n"
        "• Send <b>2 emojis</b> for an instant merged sticker.\n"
        "• Send <b>3+ emojis</b> to merge multiple combinations at once!\n\n"
        "You can also type <code>@emojimergerbot &lt;emojis&gt;</code> in any chat for inline sticker results.\n\n"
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
        "4. <b>Inline Mode:</b> Type <code>@emojimergerbot &lt;emojis&gt;</code> in any chat.\n\n"
        '💬 <b>Support / Contact:</b> <a href="https://t.me/souldumpp">Click Here</a>'
    )
    await update.message.reply_text(
        text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


async def about_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "ℹ️ <b>About This Bot</b>\n\n"
        "• <b>Purpose:</b> Merges emojis into transparent WEBP stickers on the fly.\n"
        "• <b>Engine:</b> Google Emoji Kitchen.\n"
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

    # Scenario 1: Exactly 1 Emoji -> Suggest top blends
    if len(emojis) == 1:
        base_emoji = emojis[0]
        # Include self-merge + suggestion palette
        candidates = [base_emoji] + SUGGESTION_PALETTE
        sent_count = 0

        for companion in candidates:
            if sent_count >= 5:  # Send top 5 available suggestions in DM
                break
            webp_file = await get_valid_emoji_sticker(base_emoji, companion)
            if webp_file:
                await update.message.reply_sticker(sticker=webp_file)
                sent_count += 1

        if sent_count == 0:
            await update.message.reply_text(
                "No Emoji Kitchen combinations found for this emoji."
            )
        return

    # Scenario 2: Exactly 2 Emojis -> Direct Blend
    if len(emojis) == 2:
        webp_file = await get_valid_emoji_sticker(emojis[0], emojis[1])
        if webp_file:
            await update.message.reply_sticker(sticker=webp_file)
        else:
            await update.message.reply_text(
                f"Sorry, {emojis[0]} + {emojis[1]} isn't supported by Google Emoji Kitchen yet!"
            )
        return

    # Scenario 3: 3+ Emojis -> Multi-combo Batch Merging
    pairs = list(itertools.combinations(emojis, 2))
    sent_any = False

    for e1, e2 in pairs[:6]:  # Limit to first 6 pairs to prevent spam
        webp_file = await get_valid_emoji_sticker(e1, e2)
        if webp_file:
            await update.message.reply_sticker(sticker=webp_file)
            sent_any = True

    if not sent_any:
        await update.message.reply_text(
            "Could not find valid combinations for the given emojis."
        )


# --- INLINE QUERY HANDLER ---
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
                description="Example: @emojimergerbot 🐱🚀 or @emojimergerbot 🐸",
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

    # 1 Emoji -> Show Suggestions Carousel
    if len(emojis) == 1:
        base_emoji = emojis[0]
        palette = [base_emoji] + SUGGESTION_PALETTE

        for companion in palette:
            file_id = await get_or_cache_sticker_file_id(
                context, base_emoji, companion
            )
            if file_id:
                results.append(
                    InlineQueryResultCachedSticker(
                        id=f"sug_{hash(f'{base_emoji}_{companion}')}",
                        sticker_file_id=file_id,
                    )
                )

    # 2 Emojis -> Show Direct Blend (and self-merges)
    elif len(emojis) == 2:
        e1, e2 = emojis[0], emojis[1]
        file_id = await get_or_cache_sticker_file_id(context, e1, e2)
        if file_id:
            results.append(
                InlineQueryResultCachedSticker(
                    id=f"pair_{hash(f'{e1}_{e2}')}",
                    sticker_file_id=file_id,
                )
            )
        # Also offer self-merges if distinct
        if e1 != e2:
            for em in (e1, e2):
                self_id = await get_or_cache_sticker_file_id(context, em, em)
                if self_id:
                    results.append(
                        InlineQueryResultCachedSticker(
                            id=f"self_{hash(f'{em}_{em}')}",
                            sticker_file_id=self_id,
                        )
                    )

    # 3+ Emojis -> Multi-combo Gallery
    else:
        pairs = list(itertools.combinations(emojis, 2))
        for e1, e2 in pairs[:10]:
            file_id = await get_or_cache_sticker_file_id(context, e1, e2)
            if file_id:
                results.append(
                    InlineQueryResultCachedSticker(
                        id=f"multi_{hash(f'{e1}_{e2}')}",
                        sticker_file_id=file_id,
                    )
                )

    if not results:
        results.append(
            InlineQueryResultArticle(
                id="no_results",
                title="No Combinations Available",
                description="Google Emoji Kitchen does not support this blend yet.",
                thumbnail_url="https://cdn-icons-png.flaticon.com/512/463/463612.png",
                input_message_content=InputTextMessageContent(
                    f"⚠️ No Emoji Kitchen combinations available for: {' '.join(emojis)}"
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

    # DM & Inline Query Handlers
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