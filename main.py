import asyncio
import io
import logging
import os
from dotenv import load_dotenv

load_dotenv()  # Loads variables from .env
import re
from keep_alive import start_keep_alive
import httpx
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

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

BOT_TOKEN = os.getenv("BOT_EMOJI_TOKEN", "YOUR_LOCAL_EMOJI_BOT_TOKEN")
DUMP_CHAT_ID = int(os.getenv("DUMP_CHAT_ID", "-100XXXXXXXXXX"))

EMOJI_CACHE = {}
http_client = httpx.AsyncClient(timeout=10.0)


def extract_emojis(text: str):
    return re.findall(r"[\U00010000-\U0010ffff]", text)


def get_merged_emoji_url(e1: str, e2: str) -> str:
    return f"https://emojik.vercel.app/s/{e1}_{e2}?size=512"


async def fetch_and_convert_emoji_to_webp(img_url: str) -> io.BytesIO | None:
    try:
        res = await http_client.get(img_url)
        if res.status_code == 200:
            img = Image.open(io.BytesIO(res.content)).convert("RGBA")
            bio = io.BytesIO()
            bio.name = "emoji_sticker.webp"
            img.save(bio, "WEBP")
            bio.seek(0)
            return bio
        return None
    except Exception as e:
        logging.error(f"Error downloading emoji: {e}")
        return None


async def get_valid_emoji_sticker(e1: str, e2: str) -> io.BytesIO | None:
    url1 = get_merged_emoji_url(e1, e2)
    webp = await fetch_and_convert_emoji_to_webp(url1)
    if webp:
        return webp

    url2 = get_merged_emoji_url(e2, e1)
    webp_rev = await fetch_and_convert_emoji_to_webp(url2)
    if webp_rev:
        return webp_rev

    return None


# --- CLEAN HTML COMMAND HANDLERS ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "👋 <b>Welcome!</b>\n\n"
        "Send me two emojis to merge them into a custom sticker, or type "
        "<code>@emojimergerbot &lt;emoji1&gt;&lt;emoji2&gt;</code> in any chat!\n\n"
        '🔗 <b>Developer:</b> <a href="https://t.me/souldumpp">Soul</a>'
    )
    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "🛠 <b>How to use this bot:</b>\n\n"
        "1. Send any two emojis directly in this chat.\n"
        "2. Or type <code>@emojimergerbot &lt;emoji1&gt;&lt;emoji2&gt;</code> in any chat for inline sticker previews.\n\n"
        '💬 <b>Support / Contact:</b> <a href="https://t.me/souldumpp">Click Here</a>'
    )
    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def about_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "ℹ️ <b>About This Bot</b>\n\n"
        "• <b>Purpose:</b> Merges emojis into transparent WEBP stickers on the fly.\n"
        "• <b>Engine:</b> Powered by Google Emoji Kitchen.\n"
        '• <b>Developer:</b> <a href="https://t.me/souldumpp">Soul</a>'
    )
    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def handle_emoji_dm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    emojis = extract_emojis(update.message.text or "")
    if len(emojis) >= 2:
        webp_file = await get_valid_emoji_sticker(emojis[0], emojis[1])
        if webp_file:
            await update.message.reply_sticker(sticker=webp_file)
        else:
            await update.message.reply_text(
                "Sorry, this emoji combination isn't supported by Google Emoji Kitchen yet!"
            )
    else:
        await update.message.reply_text("Please send at least 2 emojis!")


async def handle_emoji_inline(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.inline_query.query
    emojis = extract_emojis(query)
    results = []

    if len(emojis) >= 2:
        e1, e2 = emojis[0], emojis[1]
        combo_key = f"{e1}_{e2}"

        try:
            if combo_key in EMOJI_CACHE:
                file_id = EMOJI_CACHE[combo_key]
                results.append(
                    InlineQueryResultCachedSticker(
                        id=f"emoji_{hash(combo_key)}",
                        sticker_file_id=file_id,
                    )
                )
            else:
                webp_file = await get_valid_emoji_sticker(e1, e2)
                if webp_file:
                    try:
                        sent_msg = await context.bot.send_sticker(
                            chat_id=DUMP_CHAT_ID, sticker=webp_file
                        )
                        file_id = sent_msg.sticker.file_id
                        EMOJI_CACHE[combo_key] = file_id
                        await context.bot.delete_message(
                            chat_id=DUMP_CHAT_ID,
                            message_id=sent_msg.message_id,
                        )

                        results.append(
                            InlineQueryResultCachedSticker(
                                id=f"emoji_{hash(combo_key)}",
                                sticker_file_id=file_id,
                            )
                        )
                    except Exception as dump_err:
                        logging.error(f"Dump chat failed: {dump_err}")
                else:
                    results.append(
                        InlineQueryResultArticle(
                            id=f"not_found_{hash(combo_key)}",
                            title=f"Combo Not Available ({e1} + {e2})",
                            description="Google Emoji Kitchen hasn't created artwork for this pair yet!",
                            thumbnail_url="https://cdn-icons-png.flaticon.com/512/463/463612.png",
                            input_message_content=InputTextMessageContent(
                                f"⚠️ The emoji combination {e1} + {e2} is not supported yet."
                            ),
                        )
                    )

            await update.inline_query.answer(
                results, cache_time=10, is_personal=True
            )
        except Exception as e:
            logging.error(f"Error in emoji inline handler: {e}")


async def main():
    app = Application.builder().token(BOT_TOKEN).build()

    # Register Clean Command Handlers
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("about", about_command))

    # Register Text & Inline Handlers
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