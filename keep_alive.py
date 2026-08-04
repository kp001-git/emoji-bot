import os
import threading
from flask import Flask

web_app = Flask(__name__)


@web_app.route("/")
def health_check():
    return "Emoji Merger Bot is running!", 200


def run_flask():
    port = int(os.environ.get("PORT", 8080))
    web_app.run(host="0.0.0.0", port=port)


def start_keep_alive():
    threading.Thread(target=run_flask, daemon=True).start()