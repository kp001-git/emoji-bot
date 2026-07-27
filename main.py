import os
import re
from telegram import InlineQueryResultPhoto, Update
from telegram.ext import (
    Application,
    CommandHandler,
    InlineQueryHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

# Fetch token from environment variable or fallback to string
TOKEN = os.getenv("BOT_TOKEN", "8990008320:AAGrtpGSPXRCCTqzlXdA7M9hAh2TUSg1TOs")

def extract_emojis(text: str):
    """Extract individual unicode emojis from input string."""
    return re.findall(r'[\U00010000-\U0010ffff]', text)

def get_merged_emoji_url(e1: str, e2: str) -> str:
    """Uses the free Google Emoji Kitchen CDN endpoint."""
    return f"https://emojik.vercel.app/s/{e1}_{e2}?size=512"

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Responds to /start command in DM."""
    msg = (
        "👋 Welcome! Send me two emojis in DM (e.g., 🐱 🔥) "
        "or use me inline in any chat by typing `@your_bot_username 🐱 🔥`!"
    )
    await update.message.reply_text(msg)

async def handle_dm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles direct messages sent to the bot."""
    emojis = extract_emojis(update.message.text or "")
    if len(emojis) >= 2:
        img_url = get_merged_emoji_url(emojis[0], emojis[1])
        await update.message.reply_photo(
            photo=img_url,
            caption=f"Merged: {emojis[0]} + {emojis[1]}"
        )
    else:
        await update.message.reply_text("Please send at least 2 emojis! Example: 🐱 🔥")

async def handle_inline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles inline queries across any Telegram group or chat."""
    query = update.inline_query.query
    emojis = extract_emojis(query)
    results = []

    if len(emojis) >= 2:
        img_url = get_merged_emoji_url(emojis[0], emojis[1])
        results.append(
            InlineQueryResultPhoto(
                id="1",
                photo_url=img_url,
                thumbnail_url=img_url,
                caption=f"Merged: {emojis[0]} + {emojis[1]}"
            )
        )
    
    await update.inline_query.answer(results, cache_time=1)

from telegram.request import HTTPXRequest

def main():
    # Increase timeouts (connect timeout to 30s, read timeout to 30s)
    request = HTTPXRequest(connect_timeout=30.0, read_timeout=30.0)
    
    app = (
        Application.builder()
        .token(TOKEN)
        .request(request)  # <--- Pass the request settings here
        .build() 
    )
    
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_dm))
    app.add_handler(InlineQueryHandler(handle_inline))
    
    print("Bot is running locally...")
    app.run_polling()

    
if __name__ == "__main__":
    main()