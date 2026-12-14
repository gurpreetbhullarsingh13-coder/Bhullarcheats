
import os
import requests
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
API_KEY = os.getenv("API_KEY")
API_URL = "https://arnavreseller.shop/api/v1/reseller"

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton("🛒 Products", callback_data="products")],
        [InlineKeyboardButton("💳 My Account", callback_data="account")],
        [InlineKeyboardButton("📞 Support", callback_data="support")]
    ]

    await update.message.reply_text(
        "🔥 Welcome to Bhullarcheats!\n\nChoose an option:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def products(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if query.data == "products":
        try:
            response = requests.get(
                API_URL,
                headers={"X-API-Key": API_KEY},
                timeout=20
            )
            response.raise_for_status()
            data = response.json()

            text = "🛒 AVAILABLE PRODUCTS\n\n"
            items = data if isinstance(data, list) else data.get(
                "products", data.get("data", [])
            )

            if isinstance(items, dict):
                items = items.get("products", [])

            if not isinstance(items, list) or not items:
                text += "No products found. Please check API response."
            else:
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    name = item.get("name", item.get("product_name", "Product"))
                    text += f"📦 {name}\n"
                    for duration in item.get("durations", []):
                        if isinstance(duration, dict):
                            text += (
                                f"  • {duration.get('name', duration.get('duration', ''))}"
                                f" - ₹{duration.get('reseller_price', duration.get('price', 'N/A'))}\n"
                            )
                    text += "\n"

            await query.message.reply_text(text[:4000])

        except Exception as e:
            await query.message.reply_text(
                f"API error: {str(e)[:300]}"
            )

    elif query.data == "account":
        await query.message.reply_text(
            "Account and license details will be added after API verification."
        )

    elif query.data == "support":
        await query.message.reply_text("Contact support for help.")

def main():
    if not BOT_TOKEN or not API_KEY:
        raise ValueError("BOT_TOKEN or API_KEY missing in environment")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(products))
    app.run_polling()

if __name__ == "__main__":
    main()
