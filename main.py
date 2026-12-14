import os
import json
import uuid
import logging
import threading
from decimal import Decimal, InvalidOperation
from pathlib import Path
import requests

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bhullarcheats")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ARNAV_KEY = os.getenv("API_KEY", "").strip()
FAM_KEY = os.getenv("FAMGATEWAY_API_KEY", "").strip()
ADMIN_ID = 9130204509
STORE_FILE = Path(os.getenv("STORE_FILE", "store.json"))
ARNAV_URL = "https://arnavreseller.shop/api/v1/reseller"
FAM_BASE = "https://famgateway.in/api"
SUPPORT = os.getenv("SUPPORT_CONTACT", "Contact Admin")

LOCK = threading.RLock()
DEFAULT_STORE = {
    "customers": {},
    "products": [],
    "payments": [],
    "orders": [],
    "wallet_transactions": []
}

def load_store():
    with LOCK:
        if not STORE_FILE.exists():
            save_store(DEFAULT_STORE)
        try:
            data = json.loads(STORE_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Invalid store file")
        except Exception:
            log.exception("Could not read store.json")
            data = json.loads(json.dumps(DEFAULT_STORE))
        for key, value in DEFAULT_STORE.items():
            data.setdefault(key, json.loads(json.dumps(value)))
        return data

def save_store(data):
    with LOCK:
        STORE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temp = STORE_FILE.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, STORE_FILE)

def update_store(fn):
    with LOCK:
        data = load_store()
        result = fn(data)
        save_store(data)
        return result

def money(value):
    return f"₹{Decimal(str(value)):.2f}".rstrip("0").rstrip(".")

def is_admin(user):
    return bool(user and user.id == ADMIN_ID)

def ensure_customer(user):
    def work(data):
        key = str(user.id)
        c = data["customers"].setdefault(key, {
            "telegram_id": user.id, "name": user.first_name or "Customer",
            "username": user.username or "", "wallet_balance": "0.00"
        })
        c["name"] = user.first_name or c.get("name", "Customer")
        c["username"] = user.username or ""
        return dict(c)
    return update_store(work)

def wallet(user_id):
    data = load_store()
    c = data["customers"].get(str(user_id), {})
    return Decimal(str(c.get("wallet_balance", "0")))

def kb(rows):
    return InlineKeyboardMarkup(rows)

def back(target="home"):
    return [InlineKeyboardButton("⬅️ BACK", callback_data=target)]

async def edit(q, text, markup=None):
    try:
        await q.edit_message_text(text, reply_markup=markup)
    except Exception:
        await q.message.reply_text(text, reply_markup=markup)

def home_keyboard(user):
    rows = [
        [InlineKeyboardButton("🛒 PRODUCTS", callback_data="products")],
        [InlineKeyboardButton("👤 MY ACCOUNT", callback_data="account"),
         InlineKeyboardButton("📦 MY ORDERS", callback_data="orders")],
        [InlineKeyboardButton("💳 ADD FUNDS", callback_data="funds"),
         InlineKeyboardButton("🔑 MY KEYS", callback_data="keys")],
        [InlineKeyboardButton("📞 SUPPORT", callback_data="support")]
    ]
    if is_admin(user):
        rows.append([InlineKeyboardButton("⚙️ ADMIN PANEL", callback_data="admin")])
    return kb(rows)

# ---------- Reseller catalogue ----------
def fetch_arnav_products():
    if not ARNAV_KEY:
        raise RuntimeError("Render environment variable API_KEY missing")
    r = requests.get(ARNAV_URL, headers={"X-API-Key": ARNAV_KEY}, timeout=25)
    r.raise_for_status()
    body = r.json()
    items = body if isinstance(body, list) else body.get("products", body.get("data", []))
    if isinstance(items, dict):
        items = items.get("products", items.get("data", []))
    if not isinstance(items, list):
        raise ValueError("Arnav API response format unexpected")
    return items

def catalog():
    return [p for p in load_store()["products"] if p.get("active", True)]

def find_product(pid):
    for p in catalog():
        if str(p["id"]) == str(pid):
            return p
    return None

# ---------- FamGateway payment order ----------
def create_gateway_order(amount, user):
    if not FAM_KEY:
        raise RuntimeError("Render environment variable FAMGATEWAY_API_KEY missing")
    payload = {
        "amount": float(amount),
        "customer_name": f"Telegram_{user.id}",
        "webhook_url": "https://bhullarcheats-1-9hat.onrender.com/famgateway-webhook"
    }
    r = requests.post(
        f"{FAM_BASE}/create-order",
        headers={"X-Api-Key": FAM_KEY, "Content-Type": "application/json"},
        json=payload, timeout=25
    )
    r.raise_for_status()
    body = r.json()
    if body.get("status") != "success" or not isinstance(body.get("data"), dict):
        raise ValueError("FamGateway did not confirm order creation")
    return body["data"]

def save_payment(user_id, amount, gateway_data):
    order_id = str(gateway_data.get("order_id") or gateway_data.get("id") or "")
    if not order_id:
        raise ValueError("Gateway response did not include order_id")
    payment = {
        "id": uuid.uuid4().hex[:10],
        "telegram_id": int(user_id),
        "gateway_order_id": order_id,
        "amount": str(amount),
        "status": "awaiting_payment",
        "utr": "",
        "credited": False
    }
    update_store(lambda data: data["payments"].append(payment))
    return payment

def payment_buttons(gateway_data, payment_id):
    rows = []
    qr = gateway_data.get("qr_url") or gateway_data.get("qr_code_url")
    checkout = gateway_data.get("checkout_url") or gateway_data.get("payment_url")
    if qr:
        rows.append([InlineKeyboardButton("📷 OPEN PAYMENT QR", url=qr)])
    if checkout:
        rows.append([InlineKeyboardButton("💳 PAY NOW", url=checkout)])
    rows.append([InlineKeyboardButton("✅ I PAID — SUBMIT UTR", callback_data=f"utr:{payment_id}")])
    rows.append(back("funds"))
    return kb(rows)

async def send_payment(update_or_q, user, amount, is_callback=False):
    if amount < 50 or amount > 10000:
        msg = "Amount ₹50 se ₹10,000 ke beech hona chahiye."
        if is_callback:
            await edit(update_or_q, msg, kb([back("funds")]))
        else:
            await update_or_q.message.reply_text(msg)
        return
    gateway = create_gateway_order(amount, user)
    payment = save_payment(user.id, amount, gateway)
    payable = gateway.get("payable_amount", gateway.get("amount", amount))
    msg = (
        f"💳 PAYMENT ORDER CREATED\nOrder: {payment['gateway_order_id']}\n"
        f"Amount: {money(payable)}\n\n"
        "FamGateway par payment complete karein. Payment ke baad "
        "I PAID button dabakar UTR bhejein. Admin verify karke wallet credit karega."
    )
    markup = payment_buttons(gateway, payment["id"])
    if is_callback:
        await edit(update_or_q, msg, markup)
    else:
        await update_or_q.message.reply_text(msg, reply_markup=markup)

# ---------- Customer views ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ensure_customer(update.effective_user)
    await update.message.reply_text(
        "✨ BHULLARCHEATS ✨\n━━━━━━━━━━━━━━\nPremium Digital Store\nChoose an option:",
        reply_markup=home_keyboard(update.effective_user)
    )

async def show_products(q):
    items = catalog()
    if not items:
        await edit(q, "🛒 Abhi products add nahi hue. Admin panel se Arnav products import karein.", kb([back()]))
        return
    rows = [[InlineKeyboardButton("📦 " + p["name"][:45], callback_data=f"prod:{p['id']}")] for p in items[:50]]
    rows.append(back())
    await edit(q, "🛒 BHULLARCHEATS STORE\nProduct select karein:", kb(rows))

async def show_product(q, pid):
    p = find_product(pid)
    if not p:
        await edit(q, "Product nahi mila.", kb([back("products")]))
        return
    plans = p.get("plans", [])
    rows = []
    for i, plan in enumerate(plans):
        rows.append([InlineKeyboardButton(
            f"🛍️ {plan['name']} — {money(plan['price'])}",
            callback_data=f"buy:{p['id']}:{i}"
        )])
    rows.append(back("products"))
    await edit(q, f"💎 {p['name']}\n{p.get('description','')}\n\n💰 AVAILABLE PLANS", kb(rows))

async def show_account(q, user):
    c = ensure_customer(user)
    data = load_store()
    orders = [x for x in data["orders"] if x["telegram_id"] == user.id]
    await edit(q, (
        f"👤 MY ACCOUNT\nName: {c['name']}\nUsername: @{c['username'] or 'Not set'}\n"
        f"Telegram ID: {user.id}\nWallet: {money(c['wallet_balance'])}\n"
        f"Total orders: {len(orders)}"
    ), kb([back()]))

async def show_orders(q, user):
    rows = [x for x in load_store()["orders"] if x["telegram_id"] == user.id][-10:]
    msg = "📦 MY ORDERS\n\n" + ("\n".join(
        f"#{x['id']} | {x['product']} | {money(x['amount'])} | {x['status']}" for x in reversed(rows)
    ) if rows else "Abhi koi order nahi.")
    await edit(q, msg, kb([back()]))

async def show_keys(q, user):
    rows = [x for x in load_store()["orders"] if x["telegram_id"] == user.id and x.get("license_key")]
    msg = "🔑 MY KEYS\n\n" + ("\n\n".join(
        f"{x['product']}\n`{x['license_key']}`" for x in rows
    ) if rows else "Abhi koi key available nahi.")
    await edit(q, msg, kb([back()]))

async def show_funds(q):
    rows = [
        [InlineKeyboardButton("₹50", callback_data="fund:50"), InlineKeyboardButton("₹100", callback_data="fund:100")],
        [InlineKeyboardButton("₹200", callback_data="fund:200"), InlineKeyboardButton("₹500", callback_data="fund:500")],
        [InlineKeyboardButton("₹1,000", callback_data="fund:1000"), InlineKeyboardButton("₹2,000", callback_data="fund:2000")],
        [InlineKeyboardButton("✍️ Custom ₹50–₹10,000", callback_data="fund_custom")],
        back()
    ]
    await edit(q, "💳 ADD FUNDS\nAmount choose karein:", kb(rows))

# ---------- Admin ----------
async def admin_panel(q):
    rows = [
        [InlineKeyboardButton("📥 Import Arnav Products", callback_data="import")],
        [InlineKeyboardButton("➕ Add Product Manually", callback_data="add_product")],
        [InlineKeyboardButton("✏️ Edit Product Price", callback_data="edit_product")],
        [InlineKeyboardButton("🗑️ Delete Product", callback_data="delete_product")],
        [InlineKeyboardButton("💳 Pending UTR Payments", callback_data="pending_payments")],
        [InlineKeyboardButton("👥 Customers", callback_data="customers")],
        [InlineKeyboardButton("➕➖ Wallet Add/Deduct", callback_data="wallet_adjust")],
        [InlineKeyboardButton("📦 Orders", callback_data="all_orders")],
        back()
    ]
    await edit(q, "⚙️ ADMIN PANEL", kb(rows))

async def admin_payments(q):
    payments = [p for p in load_store()["payments"] if p["status"] in ("utr_submitted", "awaiting_payment")]
    if not payments:
        await edit(q, "Koi pending payment nahi.", kb([back("admin")]))
        return
    rows = []
    for p in payments[-15:]:
        rows.append([InlineKeyboardButton(
            f"{p['telegram_id']} | {money(p['amount'])} | {p['status']}",
            callback_data=f"payment:{p['id']}"
        )])
    rows.append(back("admin"))
    await edit(q, "💳 PENDING PAYMENTS\nPayment select karein:", kb(rows))

async def show_payment_admin(q, payment_id):
    p = next((x for x in load_store()["payments"] if x["id"] == payment_id), None)
    if not p:
        await edit(q, "Payment nahi mila.", kb([back("pending_payments")]))
        return
    rows = []
    if p["status"] == "utr_submitted" and not p["credited"]:
        rows += [
            [InlineKeyboardButton("✅ APPROVE & CREDIT", callback_data=f"approve:{payment_id}")],
            [InlineKeyboardButton("❌ REJECT", callback_data=f"reject:{payment_id}")]
        ]
    rows.append(back("pending_payments"))
    await edit(q, (
        f"PAYMENT DETAILS\nUser: {p['telegram_id']}\nAmount: {money(p['amount'])}\n"
        f"Gateway Order: {p['gateway_order_id']}\nUTR: {p.get('utr') or 'Not submitted'}\n"
        f"Status: {p['status']}"
    ), kb(rows))

def adjust_wallet(user_id, amount, reason):
    def work(data):
        c = data["customers"].get(str(user_id))
        if not c:
            raise ValueError("Customer not found. Ask them to press /start first.")
        new_balance = Decimal(str(c.get("wallet_balance", "0"))) + amount
        if new_balance < 0:
            raise ValueError("Wallet balance cannot be negative.")
        c["wallet_balance"] = str(new_balance.quantize(Decimal("0.01")))
        data["wallet_transactions"].append({
            "telegram_id": int(user_id), "amount": str(amount),
            "reason": reason, "balance_after": c["wallet_balance"]
        })
        return c["wallet_balance"]
    return update_store(work)

# ---------- Callback router ----------
async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d, user = q.data, q.from_user
    try:
        if d == "home":
            await edit(q, "🔥 BHULLARCHEATS MENU", home_keyboard(user))
        elif d == "products": await show_products(q)
        elif d.startswith("prod:"): await show_product(q, d.split(":")[1])
        elif d == "account": await show_account(q, user)
        elif d == "orders": await show_orders(q, user)
        elif d == "keys": await show_keys(q, user)
        elif d == "funds": await show_funds(q)
        elif d == "support": await edit(q, f"📞 Support: {SUPPORT}", kb([back()]))
        elif d.startswith("fund:"):
            await send_payment(q, user, Decimal(d.split(":")[1]), True)
        elif d == "fund_custom":
            context.user_data["action"] = "fund_custom"
            await edit(q, "₹50 se ₹10,000 tak amount bhejein:", kb([back("funds")]))
        elif d.startswith("utr:"):
            context.user_data["action"] = f"utr:{d.split(':',1)[1]}"
            await edit(q, "Payment ka UTR / transaction reference number bhejein:", kb([back("funds")]))
        elif d == "admin" and is_admin(user): await admin_panel(q)
        elif d == "import" and is_admin(user):
            remote = fetch_arnav_products()
            added = 0
            def work(data):
                nonlocal added
                known = {str(x.get("arnav_pid")) for x in data["products"]}
                for item in remote:
                    pid = str(item.get("pid") or item.get("id") or "")
                    name = item.get("product_name") or item.get("name") or "Product"
                    if pid and pid in known: continue
                    plans = []
                    for pl in item.get("durations", item.get("plans", [])) or []:
                        if isinstance(pl, dict):
                            pname = pl.get("plan") or pl.get("duration") or pl.get("name") or "Plan"
                            price = pl.get("reseller_price", pl.get("price", 0))
                            try:
                                if Decimal(str(price)) > 0:
                                    plans.append({"name": str(pname), "price": str(Decimal(str(price)))})
                            except Exception: pass
                    data["products"].append({
                        "id": uuid.uuid4().hex[:8], "arnav_pid": pid,
                        "name": str(name), "description": item.get("description", ""),
                        "active": True, "plans": plans
                    })
                    added += 1
            update_store(work)
            await edit(q, f"✅ Import complete. New products: {added}\nSelling prices ko launch se pehle check karein.", kb([back("admin")]))
        elif d == "add_product" and is_admin(user):
            context.user_data["action"] = "add_product"
            await edit(q, "Format:\nProduct Name | Plan Name | Price\nExample: VIP | 7 Days | 350", kb([back("admin")]))
        elif d in ("edit_product", "delete_product") and is_admin(user):
            rows = [[InlineKeyboardButton(p["name"][:40], callback_data=f"{'choose_edit' if d=='edit_product' else 'choose_delete'}:{p['id']}")] for p in catalog()]
            rows.append(back("admin"))
            await edit(q, "Product select karein:", kb(rows))
        elif d.startswith("choose_edit:") and is_admin(user):
            pid = d.split(":")[1]
            p = find_product(pid)
            rows = [[InlineKeyboardButton(f"{pl['name']} — {money(pl['price'])}", callback_data=f"set_price:{pid}:{i}")] for i, pl in enumerate(p.get("plans", []))]
            rows.append(back("admin"))
            await edit(q, "Plan select karein:", kb(rows))
        elif d.startswith("set_price:") and is_admin(user):
            _, pid, idx = d.split(":")
            context.user_data["action"] = f"set_price:{pid}:{idx}"
            await edit(q, "Naya selling price bhejein:", kb([back("admin")]))
        elif d.startswith("choose_delete:") and is_admin(user):
            pid = d.split(":")[1]
            update_store(lambda data: [p.update(active=False) for p in data["products"] if p["id"] == pid])
            await edit(q, "✅ Product store se hide kar diya.", kb([back("admin")]))
        elif d == "pending_payments" and is_admin(user): await admin_payments(q)
        elif d.startswith("payment:") and is_admin(user): await show_payment_admin(q, d.split(":")[1])
        elif d.startswith("approve:") and is_admin(user):
            pid = d.split(":")[1]
            def work(data):
                p = next(x for x in data["payments"] if x["id"] == pid)
                if p["credited"]: return False
                if p["status"] != "utr_submitted": raise ValueError("UTR not submitted yet")
                c = data["customers"].get(str(p["telegram_id"]))
                if not c: raise ValueError("Customer not found")
                c["wallet_balance"] = str((Decimal(str(c.get("wallet_balance", "0"))) + Decimal(p["amount"])).quantize(Decimal("0.01")))
                p["status"], p["credited"] = "approved", True
                data["wallet_transactions"].append({
                    "telegram_id": p["telegram_id"], "amount": p["amount"],
                    "reason": "Admin approved payment " + p["gateway_order_id"],
                    "balance_after": c["wallet_balance"]
                })
                return True
            credited = update_store(work)
            await edit(q, "✅ Wallet credit ho gaya." if credited else "Already credited.", kb([back("pending_payments")]))
            try:
                await context.bot.send_message(int(next(x for x in load_store()["payments"] if x["id"] == pid)["telegram_id"]), "✅ Payment approved. Wallet balance update ho gaya.")
            except Exception: pass
        elif d.startswith("reject:") and is_admin(user):
            pid = d.split(":")[1]
            update_store(lambda data: next(x for x in data["payments"] if x["id"] == pid).update(status="rejected"))
            await edit(q, "❌ Payment rejected. Wallet credit nahi hua.", kb([back("pending_payments")]))
        elif d == "customers" and is_admin(user):
            cs = list(load_store()["customers"].values())[-20:]
            msg = "👥 CUSTOMERS\n" + ("\n".join(f"{c['name']} | {c['telegram_id']} | {money(c['wallet_balance'])}" for c in cs) if cs else "No customers")
            await edit(q, msg, kb([back("admin")]))
        elif d == "wallet_adjust" and is_admin(user):
            context.user_data["action"] = "wallet_adjust"
            await edit(q, "Format bhejein:\nTelegramID | +100 ya -50\nCustomer ko pehle /start karna hoga.", kb([back("admin")]))
        elif d == "all_orders" and is_admin(user):
            orders = load_store()["orders"][-20:]
            msg = "📦 ORDERS\n" + ("\n".join(f"{x['telegram_id']} | {x['product']} | {money(x['amount'])} | {x['status']}" for x in reversed(orders)) if orders else "No orders")
            await edit(q, msg, kb([back("admin")]))
        elif d.startswith("buy:"):
            await edit(q, "⚠️ Key delivery abhi disabled hai. Arnav key-generation API confirm hone ke baad hi purchase enable hogi. Wallet se koi paisa deduct nahi hua.", kb([back("products")]))
    except Exception as e:
        log.exception("Callback failed: %s", d)
        await edit(q, f"❌ Error: {str(e)[:180]}", kb([back()]))

# ---------- Incoming text: custom amount, UTR, admin commands ----------
async def text_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    action = context.user_data.get("action")
    if not action:
        return
    user = update.effective_user
    msg = (update.message.text or "").strip()
    try:
        if action == "fund_custom":
            amount = Decimal(msg)
            if amount != amount.quantize(Decimal("0.01")) or amount < 50 or amount > 10000:
                raise ValueError("Amount ₹50–₹10,000 hona chahiye.")
            await send_payment(update, user, amount, False)
        elif action.startswith("utr:"):
            payment_id = action.split(":", 1)[1]
            def work(data):
                p = next((x for x in data["payments"] if x["id"] == payment_id and x["telegram_id"] == user.id), None)
                if not p: raise ValueError("Payment order nahi mila.")
                if p["credited"]: raise ValueError("Payment already credited.")
                p["utr"] = msg
                p["status"] = "utr_submitted"
            update_store(work)
            await update.message.reply_text("✅ UTR admin ko bhej diya. Verification ke baad wallet credit hoga.")
            try:
                await context.bot.send_message(
                    ADMIN_ID,
                    f"💳 New UTR submitted\nUser: {user.id}\nPayment ID: {payment_id}\nUTR: {msg}\nAmount: {money(next(x for x in load_store()['payments'] if x['id']==payment_id)['amount'])}",
                    reply_markup=kb([[InlineKeyboardButton("Review Payment", callback_data=f"payment:{payment_id}")]])
                )
            except Exception: log.exception("Could not notify admin")
        elif not is_admin(user):
            await update.message.reply_text("Is action ke liye admin permission chahiye.")
        elif action == "add_product":
            parts = [x.strip() for x in msg.split("|")]
            if len(parts) != 3 or not parts[0] or not parts[1]: raise ValueError("Format: Name | Plan | Price")
            price = Decimal(parts[2])
            if price <= 0: raise ValueError("Price positive hona chahiye.")
            product = {"id": uuid.uuid4().hex[:8], "arnav_pid": "", "name": parts[0], "description": "", "active": True,
                       "plans": [{"name": parts[1], "price": str(price)}]}
            update_store(lambda data: data["products"].append(product))
            await update.message.reply_text("✅ Product add ho gaya.")
        elif action.startswith("set_price:"):
            _, pid, idx = action.split(":")
            price = Decimal(msg)
            if price <= 0: raise ValueError("Price positive hona chahiye.")
            def work(data):
                p = next(x for x in data["products"] if x["id"] == pid)
                p["plans"][int(idx)]["price"] = str(price)
            update_store(work)
            await update.message.reply_text("✅ Selling price update ho gaya.")
        elif action == "wallet_adjust":
            parts = [x.strip() for x in msg.split("|")]
            if len(parts) != 2: raise ValueError("Format: TelegramID | +100 or -50")
            uid = int(parts[0])
            delta = Decimal(parts[1])
            if delta == 0: raise ValueError("Amount zero nahi ho sakta.")
            balance = adjust_wallet(uid, delta, "Admin manual adjustment")
            await update.message.reply_text(f"✅ Wallet updated. New balance: {money(balance)}")
            try: await context.bot.send_message(uid, f"Admin ne wallet update kiya. New balance: {money(balance)}")
            except Exception: pass
    except (InvalidOperation, ValueError, StopIteration) as e:
        await update.message.reply_text(f"❌ {str(e) or 'Invalid input'}")
    except Exception:
        log.exception("Text action failed")
        await update.message.reply_text("❌ Error aaya. Render Logs check karein.")
    finally:
        context.user_data.pop("action", None)

def main():
    if not BOT_TOKEN:
        raise RuntimeError("Render Environment me BOT_TOKEN missing hai.")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_messages))
    log.info("Bhullarcheats started with local JSON storage (no Supabase).")
    app.run_polling()

if __name__ == "__main__":
    main()
