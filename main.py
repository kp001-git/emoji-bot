import asyncio
import io
import logging
import os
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

# Configuration via Environment Variables
BOT_TOKEN = os.getenv("BOT_EMOJI_TOKEN", "YOUR_LOCAL_EMOJI_BOT_TOKEN")
DUMP_CHAT_ID = int(os.getenv("DUMP_CHAT_ID", "-100XXXXXXXXXX"))

EMOJI_CACHE = {}
http_client = httpx.AsyncClient(timeout=10.0)


def extract_emojis(text: str):
    return re.findall(r"[\U00010000-\U0010ffff]", text)


def get_merged_emoji_url(e1: str, e2: str) -> str:
    return f"https://emojik.vercel.app/s/{e1}_{e2}?size=512"


async def fetch_and_convert_emoji_to_webp(img_url: str) -> io.BytesIO | None:
    """Downloads PNG from API and converts it to transparent WEBP BytesIO."""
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
    """Tries original order (e1_e2), and if 404, automatically tries reverse order (e2_e1)."""
    # 1. Direct Order
    url1 = get_merged_emoji_url(e1, e2)
    webp = await fetch_and_convert_emoji_to_webp(url1)
    if webp:
        return webp

    # 2. Reverse Order Fallback
    url2 = get_merged_emoji_url(e2, e1)
    webp_rev = await fetch_and_convert_emoji_to_webp(url2)
    if webp_rev:
        return webp_rev

    return None


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Send me two emojis to merge them into a sticker, or use me inline in any chat!\n\n"
        "Updates & support: https://t.me/souldumpp"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "How to use:\n"
        "1. Send any two emojis directly in this chat.\n"
        "2. Or type @botusername <emoji1><emoji2> in any chat for inline stickers.\n\n"
        "Channel: https://t.me/souldumpp"
    )


async def about_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Emoji Merger Bot\n"
        "Powered by Google Emoji Kitchen.\n\n"
        "Developer & Updates: https://t.me/souldumpp"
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
                        img_url = get_merged_emoji_url(e1, e2)
                        results.append(
                            InlineQueryResultPhoto(
                                id=f"photo_{hash(combo_key)}",
                                photo_url=img_url,
                                thumbnail_url=img_url,
                            )
                        )
                else:
                    # In-chat warning card if no combination exists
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

    # Command Handlers
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("about", about_command))

    # Text & Inline Handlers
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