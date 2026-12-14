
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import datetime

import requests
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
API_KEY = os.getenv("API_KEY")
ADMIN_ID = 9130204509
SUPPORT = "Contact Admin"

PRODUCTS = []
PRICE_OVERRIDES = {}
ORDERS = []


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bhullarcheats is running")

    def log_message(self, *args):
        pass


def money(value):
    try:
        return f"₹{float(value):g}"
    except (ValueError, TypeError):
        return str(value)


def is_admin(user):
    return user.id == ADMIN_ID


def main_menu(user):
    rows = [
        [InlineKeyboardButton("🛒  PRODUCTS", callback_data="products")],
        [InlineKeyboardButton("👤  MY ACCOUNT", callback_data="account"),
         InlineKeyboardButton("📦  MY ORDERS", callback_data="orders")],
        [InlineKeyboardButton("🔑  MY KEYS", callback_data="keys"),
         InlineKeyboardButton("💳  ADD FUNDS", callback_data="funds")],
        [InlineKeyboardButton("📞  SUPPORT", callback_data="support")]
    ]
    if is_admin(user):
        rows.append([InlineKeyboardButton("⚙️  ADMIN PANEL", callback_data="admin")])
    return InlineKeyboardMarkup(rows)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    name = user.first_name or "Customer"
    await update.message.reply_text(
        f"✨ WELCOME TO BHULLARCHEATS ✨\n\n"
        f"Hello, {name}!\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🔥 Premium Digital Store\n"
        "⚡ Fast Service | Secure Orders\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Choose an option below:",
        reply_markup=main_menu(user)
    )


def load_products():
    global PRODUCTS
    try:
        response = requests.get(
            "https://arnavreseller.shop/api/v1/reseller/products",
            headers={"X-API-Key": API_KEY},
            timeout=20
        )
        response.raise_for_status()
        data = response.json()
        items = data if isinstance(data, list) else data.get(
            "products", data.get("data", [])
        )
        if isinstance(items, list):
            PRODUCTS = [p for p in items if isinstance(p, dict)]
    except Exception as error:
        print("Product API error:", str(error))


def product_title(product):
    return product.get("product_name", product.get("name", "Product"))


def product_plans(product, product_index):
    plans = product.get("durations", product.get("plans", []))
    result = []
    for i, plan in enumerate(plans if isinstance(plans, list) else []):
        if not isinstance(plan, dict):
            continue
        price = PRICE_OVERRIDES.get(
            f"{product_index}:{i}",
            plan.get("reseller_price", plan.get("price", 0))
        )
        label = plan.get("plan", plan.get("duration", f"Plan {i+1}"))
        result.append((i, label, price))
    return result


async def show_products(query):
    load_products()
    if not PRODUCTS:
        await query.message.reply_text(
            "❌ Products load nahi hue.\nThodi der baad try karo."
        )
        return

    keyboard = []
    for i, product in enumerate(PRODUCTS):
        keyboard.append([
            InlineKeyboardButton(
                f"📦 {product_title(product)[:45]}",
                callback_data=f"product:{i}"
            )
        ])
    keyboard.append([InlineKeyboardButton("⬅️ BACK", callback_data="home")])
    await query.message.reply_text(
        "🛒 BHULLARCHEATS STORE\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Select a panel to view full details:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def show_product(query, index):
    if index >= len(PRODUCTS):
        await query.message.reply_text("Product nahi mila. Dobara Products kholo.")
        return

    product = PRODUCTS[index]
    plans = product_plans(product, index)
    description = product.get("description", "Premium digital product")

    text = (
        f"💎 {product_title(product)}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📝 {description}\n"
        f"🆔 Product ID: {product.get('pid', 'N/A')}\n\n"
        "💰 AVAILABLE PLANS\n"
    )

    keyboard = []
    for plan_index, label, price in plans:
        text += f"\n• {label} — {money(price)}"
        keyboard.append([
            InlineKeyboardButton(
                f"🛍️ {label} | {money(price)}",
                callback_data=f"buy:{index}:{plan_index}"
            )
        ])

    if not plans:
        text += "\nPlans abhi available nahi hain."

    keyboard.append([InlineKeyboardButton("⬅️ PRODUCTS", callback_data="products")])
    await query.message.reply_text(
        text, reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def admin_panel(query):
    keyboard = [
        [InlineKeyboardButton("➕ Add Product", callback_data="add_product")],
        [InlineKeyboardButton("✏️ Edit Product Price", callback_data="edit_product")],
        [InlineKeyboardButton("🗑️ Delete Product", callback_data="delete_product")],
        [InlineKeyboardButton("📋 View Products", callback_data="products")],
        [InlineKeyboardButton("⬅️ MAIN MENU", callback_data="home")]
    ]
    await query.message.reply_text(
        "⚙️ BHULLARCHEATS ADMIN PANEL\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Manage your store using buttons.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user = query.from_user

    if data == "home":
        await query.message.reply_text(
            "🔥 BHULLARCHEATS MENU",
            reply_markup=main_menu(user)
        )

    elif data == "products":
        await show_products(query)

    elif data.startswith("product:"):
        await show_product(query, int(data.split(":")[1]))

    elif data == "account":
        await query.message.reply_text(
            "👤 MY ACCOUNT\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"Name: {user.first_name or 'N/A'}\n"
            f"Username: @{user.username if user.username else 'Not set'}\n"
            f"Telegram ID: {user.id}\n"
            f"Joined: {datetime.now().strftime('%d-%m-%Y')}\n\n"
            "Wallet balance: ₹0 (wallet setup pending)\n"
            "Total orders: 0\n"
            "Total keys: 0\n"
            "Total spent: ₹0",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ BACK", callback_data="home")]
            ])
        )

    elif data == "orders":
        await query.message.reply_text("📦 Your orders will appear here.")

    elif data == "keys":
        await query.message.reply_text("🔑 Your purchased keys will appear here.")

    elif data == "funds":
        await query.message.reply_text(
            "💳 ADD FUNDS\n\nWallet payment setup is coming soon.\n"
            "Please contact admin for now."
        )

    elif data == "support":
        await query.message.reply_text(f"📞 Support: {SUPPORT}")

    elif data == "admin":
        if not is_admin(user):
            return
        await admin_panel(query)

    elif data == "add_product":
        if not is_admin(user):
            return
        context.user_data["admin_action"] = "add_product"
        await query.message.reply_text(
            "➕ Send product in this format:\n\n"
            "Product Name | Plan Name | Price\n\n"
            "Example:\n"
            "Test Panel | 1 Day | 100"
        )

    elif data in ("edit_product", "delete_product"):
        if not is_admin(user):
            return
        if not PRODUCTS:
            load_products()
        keyboard = [
            [InlineKeyboardButton(
                product_title(p)[:40],
                callback_data=f"{'edit' if data == 'edit_product' else 'delete'}:{i}"
            )]
            for i, p in enumerate(PRODUCTS)
        ]
        keyboard.append([InlineKeyboardButton("⬅️ BACK", callback_data="admin")])
        await query.message.reply_text(
            "Select a product:",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data.startswith("edit:"):
        if not is_admin(user):
            return
        index = int(data.split(":")[1])
        plans = product_plans(PRODUCTS[index], index)
        keyboard = [
            [InlineKeyboardButton(
                f"{label} — {money(price)}",
                callback_data=f"price:{index}:{plan_index}"
            )]
            for plan_index, label, price in plans
        ]
        keyboard.append([InlineKeyboardButton("⬅️ BACK", callback_data="admin")])
        await query.message.reply_text(
            "Select the plan whose price you want to change:",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data.startswith("price:"):
        if not is_admin(user):
            return
        _, p_index, plan_index = data.split(":")
        context.user_data["admin_action"] = f"price:{p_index}:{plan_index}"
        await query.message.reply_text("Send the new price in rupees (numbers only):")

    elif data.startswith("delete:"):
        if not is_admin(user):
            return
        index = int(data.split(":")[1])
        if 0 <= index < len(PRODUCTS):
            removed = PRODUCTS.pop(index)
            await query.message.reply_text(
                f"🗑️ Removed from this bot's current session: {product_title(removed)}"
            )
        await admin_panel(query)

    elif data.startswith("buy:"):
        await query.message.reply_text(
            "🛍️ BUY KEY\n\n"
            "Wallet and verified key-purchase connection are not active yet.\n"
            "No payment or reseller balance will be charged."
        )


async def text_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    action = context.user_data.get("admin_action")
    if not action:
        return

    if not is_admin(update.effective_user):
        context.user_data.pop("admin_action", None)
        return

    message = update.message.text.strip()

    if action == "add_product":
        parts = [x.strip() for x in message.split("|")]
        if len(parts) != 3:
            await update.message.reply_text(
                "Format galat hai. Example: Test Panel | 1 Day | 100"
            )
            return
        name, plan, price = parts
        try:
            amount = float(price)
            if amount <= 0:
                raise ValueError()
        except ValueError:
            await update.message.reply_text("Valid price bhejo.")
            return

        PRODUCTS.append({
            "product_name": name,
            "description": "Added by admin",
            "durations": [{
                "plan": plan,
                "reseller_price": amount
            }]
        })
        context.user_data.pop("admin_action", None)
        await update.message.reply_text(
            f"✅ Product added for this session:\n{name}\n{plan}: {money(amount)}"
        )

    elif action.startswith("price:"):
        _, p_index, plan_index = action.split(":")
        try:
            amount = float(message)
            if amount <= 0:
                raise ValueError()
            PRICE_OVERRIDES[f"{p_index}:{plan_index}"] = amount
        except ValueError:
            await update.message.reply_text("Valid amount bhejo, jaise 150")
            return
        context.user_data.pop("admin_action", None)
        await update.message.reply_text(f"✅ New price set: {money(amount)}")


def main():
    if not BOT_TOKEN or not API_KEY:
        raise ValueError("Missing BOT_TOKEN or API_KEY in Render environment")

    port = int(os.environ.get("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_messages))

    print("Bhullarcheats started!")
    app.run_polling()


if __name__ == "__main__":
    main()
