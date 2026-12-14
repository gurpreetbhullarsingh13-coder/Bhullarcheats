
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler

import requests


BOT_TOKEN = os.getenv("BOT_TOKEN")
API_KEY = os.getenv(ags_live_46ad13cc5d8c2ec70847c462a9ee0b2aeb2344e8)


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bhullarcheats is running")

    def log_message(self, *args):
        pass


async def start(update: Update, context):
    keyboard = [
        [InlineKeyboardButton("🛒 Products", callback_data="products")],
        [InlineKeyboardButton("💳 My Account", callback_data="account")],
        [InlineKeyboardButton("📞 Support", callback_data="support")]
    ]

    await update.message.reply_text(
        "🔥 Welcome to Bhullarcheats!",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def buttons(update: Update, context):
    query = update.callback_query
    await query.answer()

    if query.data == "products":
        try:
            r = requests.get(
                "https://arnavreseller.shop/api/v1/products",,
                headers={"X-API-Key": API_KEY},
                timeout=20
            )
            r.raise_for_status()
            data = r.json()

            items = data if isinstance(data, list) else data.get(
                "products", data.get("data", [])
            )

            if not isinstance(items, list) or not items:
                await query.message.reply_text("No products found.")
                return

            result = "🛒 PRODUCTS\n\n"

            for item in items:
                if not isinstance(item, dict):
                    continue
                result += f"📦 {item.get('name', 'Product')}\n"

            await query.message.reply_text(result[:4000])

        except Exception as e:
            await query.message.reply_text(f"API Error: {str(e)[:200]}")

    elif query.data == "account":
        await query.message.reply_text("Account details coming soon.")

    elif query.data == "support":
        await query.message.reply_text("Contact support for help.")


def main():
    if not BOT_TOKEN or not API_KEY:
        raise ValueError("Missing environment keys")

    port = int(os.environ.get("PORT", "10000"))

    server = HTTPServer(("0.0.0.0", port), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(buttons))

    print("Bhullarcheats started!")
    app.run_polling()


if __name__ == "__main__":
    main()
