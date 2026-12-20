import os, json, hmac, hashlib, threading, logging, uuid, asyncio, time
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote
import requests

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, CopyTextButton
from telegram.error import TelegramError, BadRequest
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bhullarcheats")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ARNAV_KEY = os.getenv("RESELLER_API_KEY") or os.getenv("API_KEY", "")
FAM_KEY = os.getenv("FAMGATEWAY_API_KEY", "")
FAM_WEBHOOK_SECRET = os.getenv("FAMGATEWAY_WEBHOOK_SECRET", "") or FAM_KEY
SB_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SB_KEY = os.getenv("SUPABASE_KEY", "")
ADMIN_ID = 8967705774
BASE = "https://arnavreseller.shop/api/v1/reseller"
FAM_BASE = "https://famgateway.in/api"
PORT = int(os.getenv("PORT", "10000"))
SUPPORT = os.getenv("SUPPORT_CONTACT", "Bhullarcheats Support")
DEFAULT_SUPPORT_URL = "https://t.me/BhullarcheatSupport"

# Small in-process cache: supplier catalog for 3 minutes, maintenance state for 20 seconds.
_arnav_cache_lock = threading.Lock()
_arnav_products_cache = {"at": 0.0, "items": []}
_arnav_status_cache = {"at": 0.0, "data": None}

# Prevent simultaneous duplicate purchases from repeated Telegram button taps.
_active_purchase_keys = set()
_active_purchase_lock = threading.Lock()

# ---------- Supabase REST helpers ----------
def sb_headers(prefer="return=representation"):
    return {"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}",
            "Content-Type": "application/json", "Prefer": prefer}

def sb_get(table, params):
    r = requests.get(f"{SB_URL}/rest/v1/{table}", headers=sb_headers(), params=params, timeout=20)
    r.raise_for_status()
    return r.json()

def sb_post(table, payload):
    r = requests.post(f"{SB_URL}/rest/v1/{table}", headers=sb_headers(), json=payload, timeout=20)
    r.raise_for_status()
    return r.json()

def sb_patch(table, params, payload):
    r = requests.patch(f"{SB_URL}/rest/v1/{table}", headers=sb_headers(), params=params, json=payload, timeout=20)
    r.raise_for_status()
    return r.json()

def sb_delete(table, params):
    r = requests.delete(f"{SB_URL}/rest/v1/{table}", headers=sb_headers(), params=params, timeout=20)
    r.raise_for_status()

def ensure_customer(user):
    rows = sb_get("customers", {"telegram_id": f"eq.{user.id}", "select": "*", "limit": "1"})
    data = {"telegram_id": user.id, "name": user.first_name or "Customer", "username": user.username}
    if rows:
        sb_patch("customers", {"telegram_id": f"eq.{user.id}"}, data)
        return rows[0]
    return sb_post("customers", data)[0]

def wallet(user_id):
    rows = sb_get("customers", {"telegram_id": f"eq.{user_id}", "select": "wallet_balance", "limit": "1"})
    return Decimal(str(rows[0]["wallet_balance"])) if rows else Decimal("0")

def money(x):
    return f"₹{Decimal(str(x)):.2f}".rstrip("0").rstrip(".")

def is_admin(user):
    return bool(user and user.id == ADMIN_ID)

def kb(rows):
    return InlineKeyboardMarkup(rows)

def back_row(target="home"):
    return [InlineKeyboardButton("⬅️ BACK", callback_data=target)]

# Admin-editable settings are stored in Supabase table bot_settings (SQL file supplied).
def load_bot_settings():
    try:
        rows = sb_get("bot_settings", {"id": "eq.1", "select": "settings", "limit": "1"})
        if rows and isinstance(rows[0].get("settings"), dict):
            return rows[0]["settings"]
    except Exception:
        log.exception("Could not load bot_settings; using safe defaults")
    return {"support_url": DEFAULT_SUPPORT_URL, "support_text": SUPPORT, "custom_commands": {}, "resellers": []}

def save_bot_settings(settings):
    rows = sb_get("bot_settings", {"id": "eq.1", "select": "id", "limit": "1"})
    if rows:
        sb_patch("bot_settings", {"id": "eq.1"}, {"settings": settings})
    else:
        sb_post("bot_settings", {"id": 1, "settings": settings})

def reseller_record(user_id):
    settings = load_bot_settings()
    return next((r for r in settings.get("resellers", []) if str(r.get("telegram_id")) == str(user_id)), None)

def reseller_plan_price(user_id, plan):
    record = reseller_record(user_id)
    if record:
        value = (record.get("prices") or {}).get(str(plan.get("id")))
        if value is not None:
            return Decimal(str(value))
    return Decimal(str(plan.get("selling_price", 0)))

def display_plan_name(value):
    # Supplier plan name stays untouched for API purchase; only hide an accidental
    # embedded price suffix in the customer-facing label.
    import re
    return re.sub(r"\s*[-–—:]\s*₹?\s*\d+(?:[.,]\d+)?\s*$", "", str(value or "")).strip()

async def edit_or_reply(q, text, markup=None):
    try:
        await q.edit_message_text(text, reply_markup=markup)
    except BadRequest as e:
        if "Message is not modified" in str(e):
            return
        if q.message:
            await q.message.reply_text(text, reply_markup=markup)
    except TelegramError:
        if q.message:
            await q.message.reply_text(text, reply_markup=markup)
def main_keyboard(user):
    settings = load_bot_settings()
    reseller_ids = {int(x.get("telegram_id", 0)) for x in settings.get("resellers", []) if str(x.get("telegram_id", "")).isdigit()}
    rows = [
        [InlineKeyboardButton("🛒 SHOP", callback_data="products"),
         InlineKeyboardButton("🔔 UPDATES", url="https://t.me/Bhullarcheat")],
        [InlineKeyboardButton("🎁 LUCKY WHEEL", callback_data="lucky_wheel")],
        [InlineKeyboardButton("💳 ADD BALANCE", callback_data="funds"),
         InlineKeyboardButton("🕒 HISTORY", callback_data="orders")],
        [InlineKeyboardButton("👤 PROFILE", callback_data="account"),
         InlineKeyboardButton("👥 REFERRAL", callback_data="referral"),
         InlineKeyboardButton("📤 SHARE", callback_data="share")],
        [InlineKeyboardButton("🎓 TUTORIAL", callback_data="tutorial"),
         InlineKeyboardButton("💬 SUPPORT", callback_data="support")],
    ]
    if user and user.id in reseller_ids:
        rows.append([InlineKeyboardButton("🏪 RESELLER PANEL", callback_data="reseller_panel")])
    if is_admin(user):
        rows.append([InlineKeyboardButton("⚙️ ADMIN PANEL", callback_data="admin")])
    return kb(rows)

# ---------- Arnav reseller ----------
def arnav_request(method, path, **kwargs):
    if not ARNAV_KEY:
        raise RuntimeError("API_KEY missing")
    headers = kwargs.pop("headers", {})
    headers.update({"X-API-Key": ARNAV_KEY, "Accept": "application/json"})
    if method.upper() == "POST":
        headers.setdefault("Content-Type", "application/json")
    response = requests.request(method, f"{BASE}{path}", headers=headers, timeout=kwargs.pop("timeout", 30), **kwargs)
    try:
        data = response.json()
    except ValueError:
        data = {"detail": {"error": response.text[:500], "code": "INVALID_RESPONSE"}}
    if not response.ok:
        detail = data.get("detail", {}) if isinstance(data, dict) else {}
        code = detail.get("code", "HTTP_ERROR") if isinstance(detail, dict) else "VALIDATION_ERROR"
        message = detail.get("error", str(detail)) if isinstance(detail, dict) else str(detail)
        raise RuntimeError(f"ARNAV_{response.status_code}:{code}:{message}")
    return data

def arnav_get_products():
    data = arnav_request("GET", "/products", timeout=30)
    items = data if isinstance(data, list) else data.get("products", data.get("data", []))
    if not isinstance(items, list):
        raise ValueError("Unexpected Arnav products response")
    return items

def arnav_products_cached(force=False):
    now = time.monotonic()
    with _arnav_cache_lock:
        if not force and _arnav_products_cache["items"] and now - _arnav_products_cache["at"] < 180:
            return _arnav_products_cache["items"]
    items = arnav_get_products()
    with _arnav_cache_lock:
        _arnav_products_cache.update({"at": time.monotonic(), "items": items})
    return items

def arnav_health(): return arnav_request("GET", "")
def arnav_me(): return arnav_request("GET", "/me")
def arnav_status(force=False):
    now = time.monotonic()
    with _arnav_cache_lock:
        if not force and _arnav_status_cache["data"] is not None and now - _arnav_status_cache["at"] < 20:
            return _arnav_status_cache["data"]
    data = arnav_request("GET", "/status")
    with _arnav_cache_lock:
        _arnav_status_cache.update({"at": time.monotonic(), "data": data})
    return data
def arnav_orders(status="all", limit=20, offset=0):
    return arnav_request("GET", "/orders", params={"status":status,"limit":limit,"offset":offset})
def arnav_order(order_id): return arnav_request("GET", f"/orders/{quote(str(order_id), safe='')}")
def arnav_transactions(): return arnav_request("GET", "/transactions")
def arnav_logs(limit=50): return arnav_request("GET", "/logs", params={"limit":limit})
def arnav_reset_options(key): return arnav_request("GET", "/keys/reset-options", params={"key":key})
def arnav_reset(key, api_id, action, password=None):
    body={"key":key,"api_id":str(api_id),"action":action}
    if password is not None: body["password"]=password
    return arnav_request("POST", "/keys/reset", json=body, timeout=90)

def get_catalog():
    products = sb_get("products", {"select": "*", "active": "eq.true", "order": "id.asc"})
    output = []
    for p in products:
        plans = sb_get("plans", {"select": "*", "product_id": f"eq.{p['id']}", "active": "eq.true", "order": "id.asc"})
        p["plans"] = plans
        output.append(p)
    return output

# ---------- Payment creation and webhook ----------
def create_fam_order(amount, user):
    payload = {"amount": float(amount), "customer_name": f"Telegram_{user.id}",
               "webhook_url": f"https://{os.getenv('RENDER_EXTERNAL_HOSTNAME','bhullarcheats-1-9hat.onrender.com')}/famgateway-webhook"}
    r = requests.post(f"{FAM_BASE}/create-order", headers={"X-Api-Key": FAM_KEY,
                         "Content-Type": "application/json"}, json=payload, timeout=25)
    r.raise_for_status()
    data = r.json()
    if data.get("status") != "success" or not isinstance(data.get("data"), dict):
        raise ValueError("FamGateway did not return a successful order")
    return data["data"]

def verify_fam_order(order_id, attempts=3):
    """Verify a FamGateway order, retrying temporary gateway/network failures.

    A timeout/408 is an UNKNOWN result, not a failed payment. The caller leaves
    the payment pending and the background checker will try again later.
    """
    url = f"{FAM_BASE}/verify-order.php"
    last_error = None
    for attempt in range(max(1, int(attempts))):
        try:
            response = requests.get(
                url,
                headers={"X-Api-Key": FAM_KEY},
                params={"order_id": order_id},
                timeout=(10, 35),
            )
            if response.status_code == 408 or response.status_code == 429 or response.status_code >= 500:
                last_error = requests.HTTPError(
                    f"{response.status_code} Server response from FamGateway",
                    response=response,
                )
                if attempt + 1 < attempts:
                    time.sleep(2 ** attempt)
                    continue
                raise last_error
            response.raise_for_status()
            return response.json()
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(2 ** attempt)
                continue
            raise
    if last_error:
        raise last_error
    raise RuntimeError("FamGateway verification could not be completed")

def _fam_verified_fields(response):
    """Normalize the documented FamGateway verify response and nested variants."""
    if not isinstance(response, dict):
        raise ValueError("FamGateway verification returned invalid JSON")
    body = response.get("data")
    if not isinstance(body, dict):
        body = response.get("order")
    if not isinstance(body, dict):
        body = response
    status = str(body.get("payment_status") or body.get("status") or
                 response.get("payment_status") or response.get("status") or "").strip().lower()
    # Some API versions wrap the transaction details one level deeper.
    details = body.get("transaction") or body.get("payment")
    if isinstance(details, dict):
        for key in ("utr", "transaction_id", "amount", "payable_amount"):
            if not body.get(key) and details.get(key) is not None:
                body[key] = details[key]
    utr = str(body.get("utr") or body.get("bank_utr") or body.get("reference_number") or
              response.get("utr") or "").strip()
    txn = str(body.get("transaction_id") or body.get("txn_id") or
              response.get("transaction_id") or response.get("txn_id") or "").strip()
    amount_value = body.get("amount") or body.get("payable_amount") or response.get("amount")
    if amount_value is None:
        raise ValueError("FamGateway verification did not include amount")
    amount = Decimal(str(amount_value))
    if status not in ("success", "paid", "completed"):
        raise ValueError(f"FamGateway order is not paid (status={status or 'missing'})")
    if not utr:
        raise ValueError("FamGateway verified payment has no UTR")
    return amount, utr, txn


def credit_verified_fam_payment(order_id, event=None):
    """Verify with gateway, then atomically credit wallet through Supabase RPC."""
    order_id = str(order_id or "").strip()
    if not order_id:
        raise ValueError("Missing FamGateway order_id")
    verified = verify_fam_order(order_id)
    amount, utr, txn = _fam_verified_fields(verified)
    rows = sb_get("payments", {"gateway_order_id": f"eq.{order_id}",
                                "select": "gateway_order_id,telegram_id,amount,status,credited,utr",
                                "limit": "1"})
    if not rows:
        raise ValueError(f"Payment order {order_id} not found in Supabase")
    payment = rows[0]
    if payment.get("credited"):
        log.info("Payment already credited; ignoring duplicate order %s", order_id)
        return "already_credited"
    expected_amount = Decimal(str(payment["amount"]))
    if expected_amount != amount:
        raise ValueError(f"Amount mismatch for {order_id}: database={expected_amount}, gateway={amount}")

    # One database transaction locks the payment row, checks duplicate UTR, and updates wallet.
    payload = {"p_order_id": order_id, "p_telegram_id": int(payment["telegram_id"]),
               "p_amount": float(amount), "p_utr": utr}
    r = requests.post(f"{SB_URL}/rest/v1/rpc/credit_wallet",
                      headers=sb_headers("return=minimal"), json=payload, timeout=20)
    r.raise_for_status()
    # Save the gateway's separate transaction reference for the admin payment list.
    if txn:
        sb_patch("payments", {"gateway_order_id": f"eq.{order_id}"}, {"transaction_id": txn})
    log.info("Wallet credited for FamGateway order %s; amount=%s", order_id, amount)
    return "credited"


def handle_webhook(raw, signature):
    # FamGateway signs the exact raw JSON bytes using HMAC-SHA256.
    secret = FAM_WEBHOOK_SECRET or FAM_KEY
    if not secret:
        raise RuntimeError("FAMGATEWAY_WEBHOOK_SECRET / FAMGATEWAY_API_KEY missing")
    expected = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    supplied = (signature or "").strip()
    if not supplied or not hmac.compare_digest(expected, supplied):
        raise PermissionError("Invalid FamGateway signature")
    event = json.loads(raw.decode("utf-8"))
    if not isinstance(event, dict):
        raise ValueError("Invalid webhook payload")
    if event.get("event") != "payment.success" and str(event.get("status", "")).lower() != "success":
        log.info("Ignoring non-success FamGateway event")
        return
    credit_verified_fam_payment(event.get("order_id"), event)


def recover_pending_fam_payments(limit=50):
    """Verify recent pending payments directly with FamGateway and credit paid orders."""
    rows = sb_get("payments", {"select": "gateway_order_id,telegram_id,amount,status,credited,utr",
                                "credited": "eq.false", "status": "eq.pending",
                                "order": "id.desc", "limit": str(limit)})
    credited, already, failed = [], [], []
    for payment in rows:
        oid = str(payment.get("gateway_order_id") or "")
        if not oid:
            failed.append("missing order id")
            continue
        try:
            result = credit_verified_fam_payment(oid)
            if result == "credited":
                credited.append(oid)
            else:
                already.append(oid)
        except Exception as exc:
            log.warning("Pending payment reconciliation failed for %s: %s", oid, exc)
            failed.append(f"{oid}: {str(exc)[:100]}")
    return len(rows), credited, already, failed


# ---------- Automatic FamGateway payment checker ----------
_auto_payment_lock = threading.Lock()


def automatic_payment_checker():
    """Background fallback for missed/early FamGateway webhooks."""
    log.info("Automatic FamGateway payment checker started")
    while True:
        if _auto_payment_lock.acquire(blocking=False):
            try:
                total, credited, already, failed = recover_pending_fam_payments(50)
                if credited:
                    log.info("AUTOMATIC WALLET CREDITS: %s", ", ".join(credited))
                if failed:
                    log.warning("Automatic payment checks failed: %s", failed[:10])
            except Exception:
                log.exception("Automatic FamGateway checker error")
            finally:
                _auto_payment_lock.release()
        time.sleep(30)


# ---------- HTTP server ----------
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers()
        self.wfile.write(b"Bhullarcheats is running")

    def do_POST(self):
        if self.path != "/famgateway-webhook":
            self.send_response(404); self.end_headers(); return
        try:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            handle_webhook(raw, self.headers.get("X-FamGateway-Signature", ""))
            self.send_response(200); self.end_headers(); self.wfile.write(b"OK")
        except PermissionError:
            self.send_response(401); self.end_headers(); self.wfile.write(b"Invalid signature")
        except Exception:
            log.exception("Webhook processing failed")
            self.send_response(500); self.end_headers(); self.wfile.write(b"Processing failed")

    def log_message(self, *args):
        pass

# ---------- Telegram handlers ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        ensure_customer(update.effective_user)
        await update.message.reply_text(
            "🎉 WELCOME TO BHULLARCHEATS 🎉\n━━━━━━━━━━━━━━━━━━\n"
            "💎 Premium Gaming Keys & Panels\n\n"
            "✨ Wide Product Catalog\n🚀 Instant Key Delivery\n💳 Secure UPI Payments\n🎁 Rewards & Offers\n🎧 Customer Support\n\n"
            "👇 Select an option below:",
            reply_markup=main_keyboard(update.effective_user)
        )
    except Exception:
        log.exception("Start/customer DB failed")
        await update.message.reply_text("⚠️ Store database connect nahi ho pa raha. Admin se contact karo.")

async def show_products(q):
    try:
        catalog = get_catalog()
        if not catalog:
            # API discovery only; admin must import products into persistent catalog.
            remote = arnav_get_products()
            lines = ["🛒 ARNV PRODUCTS FOUND", "Admin panel se import/price set karna baaki hai."]
            lines += [f"• {p.get('product_name', p.get('name','Product'))}" for p in remote[:20]]
            await edit_or_reply(q, "\n".join(lines), kb([[InlineKeyboardButton("⬅️ BACK", callback_data="home")]]))
            return
        rows = [[InlineKeyboardButton(f"📦 {p['name'][:48]}", callback_data=f"prod:{p['id']}")] for p in catalog]
        rows.append(back_row())
        await edit_or_reply(q, "🛒 BHULLARCHEATS STORE\nSelect a product:", kb(rows))
    except Exception:
        log.exception("Product list failed")
        await edit_or_reply(q, "❌ Products load nahi hue. Admin Arnav API aur Supabase check kare.", kb([back_row()]))

async def show_product(q, pid, user=None):
    products = sb_get("products", {"id": f"eq.{pid}", "active": "eq.true", "select": "*", "limit": "1"})
    if not products:
        await edit_or_reply(q, "Product nahi mila.", kb([back_row("products")]))
        return
    # Supabase REST returns a list of rows, even when limit=1.
    p = products[0]
    plans = sb_get("plans", {"product_id": f"eq.{pid}", "active": "eq.true", "select": "*", "order": "id.asc"})
    rows = [[InlineKeyboardButton(f"🛍️ {display_plan_name(x['plan_name'])} — {money(reseller_plan_price(user.id, x) if user and reseller_record(user.id) else x['selling_price'])}", callback_data=f"buy:{pid}:{x['id']}")] for x in plans]
    rows.append(back_row("products"))
    await edit_or_reply(q, f"💎 {p['name']}\n━━━━━━━━━━━━━━\n{p.get('description') or 'Premium digital product'}\n\n💰 AVAILABLE PLANS", kb(rows))

async def account(q, user):
    ensure_customer(user)
    bal = wallet(user.id)
    orders = sb_get("orders", {"telegram_id": f"eq.{user.id}", "select": "id,status,amount", "limit": "200"})
    spent = sum((Decimal(str(o["amount"])) for o in orders if o.get("status") == "success"), Decimal("0"))
    await edit_or_reply(q, f"👤 MY ACCOUNT\nName: {user.first_name or '-'}\nUsername: @{user.username or 'Not set'}\nTelegram ID: {user.id}\nWallet: {money(bal)}\nTotal orders: {len(orders)}\nTotal spent: {money(spent)}", kb([back_row()]))

async def show_orders(q, user):
    rows = sb_get("orders", {"telegram_id": f"eq.{user.id}", "select": "id,amount,status,created_at", "order": "id.desc", "limit": "10"})
    text = "📦 MY ORDERS\n\n" + ("\n".join(f"#{x['id']} | {money(x['amount'])} | {x['status']}" for x in rows) if rows else "Abhi koi order nahi.")
    await edit_or_reply(q, text, kb([back_row()]))

async def show_keys(q, user):
    rows = sb_get("orders", {"telegram_id": f"eq.{user.id}", "status": "eq.success", "select": "id,license_key,created_at", "order": "id.desc", "limit": "20"})
    text = "🔑 MY KEYS\n\n" + ("\n\n".join(f"Order #{x['id']}\n`{x['license_key'] or 'Key unavailable'}`" for x in rows) if rows else "Abhi koi key nahi.")
    buttons = []
    for x in rows:
        key_value = str(x.get("license_key") or "")
        if key_value:
            buttons.append([InlineKeyboardButton(f"📋 COPY KEY — Order #{x['id']}", copy_text=CopyTextButton(text=key_value))])
            buttons.append([InlineKeyboardButton(f"⚙️ Manage key — Order #{x['id']}", callback_data=f"keymanage:{x['id']}")])
    buttons.append(back_row())
    await edit_or_reply(q, text, kb(buttons))

async def funds(q):
    rows = [[InlineKeyboardButton(f"₹{v}", callback_data=f"fundamt:{v}") for v in (50,100)],
            [InlineKeyboardButton(f"₹{v}", callback_data=f"fundamt:{v}") for v in (200,500)],
            [InlineKeyboardButton(f"₹{v}", callback_data=f"fundamt:{v}") for v in (1000,2000)],
            [InlineKeyboardButton("✍️ Custom ₹50–₹10,000", callback_data="fundcustom")], back_row()]
    await edit_or_reply(q, "💳 ADD FUNDS\nChoose amount (₹50–₹10,000):", kb(rows))

def fam_qr_image(order):
    # FamGateway response keys can vary by account/API version. Only use a returned image URL/data URI.
    for key in ("qr_url", "qr_image_url", "qr_code_url", "qr_image", "qr"):
        value = order.get(key)
        if isinstance(value, str) and (value.startswith("https://") or value.startswith("http://") or value.startswith("data:image/")):
            return value
    return None

async def send_payment_details(q, user, amount, order):
    order_id = str(order.get("order_id") or order.get("id") or "")
    if not order_id:
        raise ValueError("FamGateway response did not include order_id")
    payable = order.get("payable_amount", order.get("amount", amount))
    sb_post("payments", {"telegram_id": user.id, "gateway_order_id": order_id,
                         "amount": float(amount), "status": "pending", "credited": False})
    image_url = fam_qr_image(order)
    checkout = order.get("checkout_url") or order.get("payment_url")
    rows = []
    if checkout:
        rows.append([InlineKeyboardButton("💳 OPEN PAYMENT PAGE", url=str(checkout))])
    rows.append(back_row("funds"))
    caption = (f"💳 FAMPAY PAYMENT\nOrder: {order_id}\nAmount: {money(payable)}\n\n"
               "QR scan karke payment karein. Wallet sirf FamGateway verification ke baad automatically credit hoga.")
    if image_url:
        # Show the actual gateway-provided QR in Telegram, not just a link.
        try:
            await q.message.reply_photo(photo=image_url, caption=caption, reply_markup=kb(rows))
            try: await q.delete_message()
            except Exception: pass
            return
        except Exception:
            log.exception("FamGateway QR image could not be sent; falling back to payment page")
    await edit_or_reply(q, caption + "\n\nQR image response mein nahi mila. Payment page open karein.", kb(rows))

async def make_payment(q, user, amount):
    if amount < 50 or amount > 10000:
        await edit_or_reply(q, "Amount ₹50 se ₹10,000 ke beech hona chahiye.", kb([back_row("funds")]))
        return
    order = create_fam_order(amount, user)
    await send_payment_details(q, user, amount, order)

async def admin_panel(q):
    rows = [
        [InlineKeyboardButton("📥 Import Arnav Products", callback_data="admin_import")],
        [InlineKeyboardButton("➕ Add New Panel", callback_data="admin_add_panel")],
        [InlineKeyboardButton("🛠️ Manage Panels", callback_data="admin_manage")],
        [InlineKeyboardButton("➕ Add Plan", callback_data="admin_add_plan")],
        [InlineKeyboardButton("✏️ Edit Plan / Price", callback_data="admin_edit_plan")],
        [InlineKeyboardButton("🗑️ Delete Plan", callback_data="admin_delete_plan")],
        [InlineKeyboardButton("👥 Customers", callback_data="admin_customers")],
        [InlineKeyboardButton("🤝 Manage Resellers", callback_data="admin_resellers")],
        [InlineKeyboardButton("➕ Add Wallet Balance", callback_data="admin_wallet_add")],
        [InlineKeyboardButton("➖ Deduct Wallet Balance", callback_data="admin_wallet_deduct")],
        [InlineKeyboardButton("💳 Payments", callback_data="admin_payments")],
        [InlineKeyboardButton("♻️ Recover Paid Payments", callback_data="admin_recover_payments")],
        [InlineKeyboardButton("📦 Orders", callback_data="admin_orders")],
        [InlineKeyboardButton("📊 Arnav Account / Status", callback_data="arnav_info")],
        [InlineKeyboardButton("🧾 Arnav Transactions", callback_data="arnav_transactions")],
        [InlineKeyboardButton("📜 Arnav API Logs", callback_data="arnav_logs")],
        [InlineKeyboardButton("📦 Arnav Orders", callback_data="arnav_orders")],
        [InlineKeyboardButton("🧩 Bot Settings / Custom Commands", callback_data="admin_bot_settings")],
        back_row()
    ]
    await edit_or_reply(q, "⚙️ ADMIN PANEL\nPanels aur prices yahan se manage karo:", kb(rows))


# ---------- Arnav key purchase ----------
def arnav_generate_key(arnav_pid, exact_plan, idempotency_key):
    payload = {
        "pid": int(arnav_pid),
        "plan": str(exact_plan),
        "quantity": 1,
        "idempotency_key": str(idempotency_key),
    }
    # Supplier may take around a minute; keep timeout >= 90 seconds.
    return arnav_request("POST", "/keys/generate", json=payload, timeout=100)


def arnav_extract_key(data):
    keys = data.get("keys")
    if isinstance(keys, list) and keys:
        first = keys[0]
        if isinstance(first, str) and first.strip():
            return first.strip()
        if isinstance(first, dict):
            value = first.get("key") or first.get("license_key") or first.get("value")
            if value:
                return str(value).strip()

    for field in ("key", "license_key", "key_text"):
        value = data.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def rpc(name, payload):
    # reserve_arnav_purchase returns the local order ID, so request its representation.
    response = requests.post(
        f"{SB_URL}/rest/v1/rpc/{name}",
        headers=sb_headers("return=representation"),
        json=payload,
        timeout=30,
    )
    response.raise_for_status()
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return None


async def _purchase_plan_impl(q, user, product_id, plan_id):
    # Make sure the customer row exists before the atomic wallet reservation.
    ensure_customer(user)

    products = sb_get(
        "products",
        {"id": f"eq.{product_id}", "active": "eq.true", "select": "*", "limit": "1"},
    )
    plans = sb_get(
        "plans",
        {"id": f"eq.{plan_id}", "product_id": f"eq.{product_id}",
         "active": "eq.true", "select": "*", "limit": "1"},
    )
    if not products or not plans:
        await edit_or_reply(q, "❌ Product ya plan available nahi hai.", kb([back_row("products")]))
        return

    product, plan = products[0], plans[0]

    # Do not debit the wallet again while an earlier purchase for this same
    # customer/panel/plan is still pending or processing.
    try:
        pending_rows = sb_get(
            "orders",
            {"telegram_id": f"eq.{user.id}",
             "product_id": f"eq.{product_id}",
             "plan_id": f"eq.{plan_id}",
             "status": "in.(pending,processing)",
             "select": "id,status,created_at",
             "order": "id.desc", "limit": "1"},
        )
    except Exception:
        log.exception("Could not check for an existing pending purchase")
        await edit_or_reply(q, "⚠️ Purana order check nahi ho paaya. Safety ke liye abhi dobara buy mat karo; thodi der baad try karo ya admin se contact karo.", kb([back_row("orders")]))
        return
    if pending_rows:
        old_order = pending_rows[0]
        await edit_or_reply(
            q,
            f"⏳ Tumhara pehle wala Order #{old_order['id']} abhi {old_order.get('status', 'pending')} hai. Duplicate purchase nahi ki gayi aur wallet se dobara paisa nahi kata. Admin se order verify karwao.",
            kb([back_row("orders")]),
        )
        return

    if not product.get("arnav_pid"):
        await edit_or_reply(q, "❌ Is panel ka Arnav PID set nahi hai. Admin se contact karo.", kb([back_row("products")]))
        return

    exact_plan = str(plan["plan_name"])
    amount = reseller_plan_price(user.id, plan) if reseller_record(user.id) else Decimal(str(plan["selling_price"]))
    if amount <= 0:
        await edit_or_reply(q, "❌ Is plan ki price sahi set nahi hai. Admin se contact karo.", kb([back_row("products")]))
        return

    # Check supplier maintenance and validate the exact live PID/plan before taking customer money.
    try:
        status = await asyncio.to_thread(arnav_status)
        if status.get("maintenance"):
            reason = status.get("maintenance_reason") or "Supplier maintenance chal rahi hai."
            await edit_or_reply(q, f"⛔ Abhi purchase band hai. {reason}", kb([back_row("products")]))
            return
        live_products = await asyncio.to_thread(arnav_products_cached)
        live_product = next((x for x in live_products if int(x.get("pid") or 0) == int(product["arnav_pid"])), None)
        live_plans = (live_product or {}).get("durations", [])
        if not any(isinstance(x, dict) and x.get("plan") == exact_plan for x in live_plans):
            # Force a fresh catalog read once before rejecting a stale local plan.
            live_products = await asyncio.to_thread(arnav_products_cached, True)
            live_product = next((x for x in live_products if int(x.get("pid") or 0) == int(product["arnav_pid"])), None)
            live_plans = (live_product or {}).get("durations", [])
            if not any(isinstance(x, dict) and x.get("plan") == exact_plan for x in live_plans):
                await edit_or_reply(q, "❌ Supplier ka plan update ho gaya hai. Admin ko Arnav Products re-import karne ko bolo.", kb([back_row("products")]))
                return
    except Exception as exc:
        log.exception("Arnav pre-purchase check failed")
        await edit_or_reply(q, f"⚠️ Supplier check abhi nahi ho paaya: {str(exc)[:250]}", kb([back_row("products")]))
        return

    # A unique UUID is created once, stored with the pending sale, and reused on every retry.
    idem = str(uuid.uuid4())
    try:
        reserved = await asyncio.to_thread(
            rpc,
            "reserve_arnav_purchase",
            {
                "p_telegram_id": int(user.id),
                "p_product_id": int(product_id),
                "p_plan_id": int(plan_id),
                "p_amount": float(amount),
                "p_arnav_pid": int(product["arnav_pid"]),
                "p_arnav_plan": exact_plan,
                "p_idempotency_key": idem,
            },
        )
        if isinstance(reserved, list):
            reserved = reserved[0] if reserved else None
        if isinstance(reserved, dict):
            reserved = (reserved.get("reserve_arnav_purchase")
                        or reserved.get("id") or reserved.get("order_id"))
        if not reserved:
            raise ValueError("Supabase did not return local order ID")
        order_id = int(reserved)
    except requests.HTTPError as exc:
        body = exc.response.text if exc.response is not None else ""
        if "INSUFFICIENT_CUSTOMER_WALLET" in body:
            await edit_or_reply(
                q,
                f"❌ Wallet balance kam hai.\nPlan price: {money(amount)}\nYour balance: {money(wallet(user.id))}",
                kb([[InlineKeyboardButton("💳 ADD FUNDS", callback_data="funds")], back_row("products")]),
            )
            return
        log.exception("Could not reserve purchase")
        await edit_or_reply(q, "❌ Wallet/order reserve nahi hua. Koi paisa deduct nahi hua. Admin se contact karo.", kb([back_row("products")]))
        return
    except Exception:
        log.exception("Could not reserve purchase")
        await edit_or_reply(q, "❌ Purchase start nahi hua. Koi paisa deduct nahi hua.", kb([back_row("products")]))
        return

    await edit_or_reply(q, f"⏳ Order #{order_id} process ho raha hai. Please wait…", None)

    try:
        result = None
        # The same UUID and exact same request are used for safe retries.
        for attempt in range(6):
            try:
                result = await asyncio.to_thread(
                    arnav_generate_key, product["arnav_pid"], exact_plan, idem
                )
                break
            except RuntimeError as exc:
                err = str(exc)
                # Cloudflare/Arnav 502/503/504 responses are transient. Retry
                # with the EXACT same idempotency key so a request that reached
                # Arnav cannot create a second supplier order.
                transient_5xx = err.startswith(("ARNAV_500:", "ARNAV_502:", "ARNAV_503:", "ARNAV_504:"))
                if "IDEMPOTENCY_IN_PROGRESS" in err and attempt < 5:
                    wait_seconds = 15
                elif transient_5xx and attempt < 5:
                    wait_seconds = min(10 * (attempt + 1), 30)
                    log.warning("Transient Arnav server error for local order %s; retry %s/5 in %ss: %s", order_id, attempt + 1, wait_seconds, err[:300])
                else:
                    raise
                await asyncio.sleep(wait_seconds)
                continue
            except requests.RequestException as exc:
                if attempt < 5:
                    wait_seconds = min(10 * (attempt + 1), 30)
                    log.warning("Arnav network error for local order %s; retry %s/5 in %ss: %s", order_id, attempt + 1, wait_seconds, str(exc)[:200])
                    await asyncio.sleep(wait_seconds)
                    continue
                raise

        if not isinstance(result, dict):
            raise RuntimeError("ARNAV_RESULT_UNCONFIRMED")

        body = result.get("data") if isinstance(result.get("data"), dict) else result
        license_key = arnav_extract_key(body)
        arnav_order_id = str(body.get("order_id") or body.get("id") or "")
        if not license_key:
            log.error("Arnav response had no recognizable key for local order %s; response fields=%s", order_id, sorted(body.keys()))
            await edit_or_reply(
                q,
                f"⚠️ Order #{order_id} ka result confirm nahi hua. Safety ke liye amount hold par hai. Duplicate purchase mat karna; admin order check karega.",
                kb([back_row("orders")]),
            )
            return

        # If key_text contains delivery instructions/password details, show the full text.
        delivery_text = body.get("key_text")
        if not isinstance(delivery_text, str) or not delivery_text.strip():
            delivery_text = f"🔑 {license_key}"

        await asyncio.to_thread(
            rpc,
            "complete_arnav_purchase",
            {
                "p_order_id": order_id,
                "p_arnav_order_id": arnav_order_id,
                "p_license_key": str(license_key),
            },
        )
        await edit_or_reply(
            q,
            f"💎 PAYMENT SUCCESSFUL 💎\n━━━━━━━━━━━━━━\n"
            f"🧾 Order ID: #{order_id}\n📦 Product: {product['name']}\n"
            f"🏷️ Plan: {exact_plan}\n💰 Paid: {money(amount)}\n"
            f"💳 Payment: Wallet Balance\n\n🔑 YOUR KEY\n{delivery_text}\n\n"
            f"💵 Remaining Balance: {money(wallet(user.id))}\n"
            f"✅ Key MY KEYS mein bhi save hai.",
            kb(
                ([[InlineKeyboardButton("📋 COPY KEY", copy_text=CopyTextButton(text=str(license_key)))]]
                 if len(str(license_key)) <= 256 else [])
                + [back_row("home")]
            ),
        )

    except Exception as exc:
        error_text = str(exc)
        log.exception("Arnav purchase failed for local order %s", order_id)

        # If supplier says the catalog changed, refresh it before resolving the local sale.
        if "INVALID_PRODUCT_OR_PLAN" in error_text:
            try:
                await asyncio.to_thread(arnav_products_cached, True)
            except Exception:
                log.exception("Could not refresh Arnav catalog after INVALID_PRODUCT_OR_PLAN")

        # These supplier responses explicitly mean no key was delivered/charged.
        definite_failure = any(code in error_text for code in (
            "ARNAV_400:INVALID_PRODUCT_OR_PLAN",
            "ARNAV_402:INSUFFICIENT_BALANCE",
            "ARNAV_409:IDEMPOTENCY_KEY_REUSED",
            "ARNAV_409:IDEMPOTENCY_KEY_UNAVAILABLE",
            "ARNAV_502:FULFILLMENT_FAILED",
            "ARNAV_503:MAINTENANCE_ACTIVE",
        ))
        if definite_failure:
            try:
                await asyncio.to_thread(
                    rpc,
                    "refund_arnav_purchase",
                    {"p_order_id": order_id, "p_reason": error_text[:250]},
                )
                await edit_or_reply(
                    q,
                    f"❌ Purchase fail ho gaya. {money(amount)} customer wallet mein refund kar diya gaya.\nOrder: #{order_id}",
                    kb([back_row("products")]),
                )
                return
            except Exception:
                log.exception("Refund RPC failed for order %s", order_id)

        # Timeouts, unknown errors and in-progress conflicts are held for reconciliation.
        await edit_or_reply(
            q,
            f"⚠️ Order #{order_id} abhi confirm nahi hua. Safety ke liye amount hold par hai; duplicate buy mat karna. Admin Arnav Orders check karke resolve karega.",
            kb([back_row("orders")]),
        )


async def purchase_plan(q, user, product_id, plan_id):
    # Fast in-memory guard prevents double taps from creating two reservations
    # before the database's pending-order check can see the first one.
    guard_key = (int(user.id), int(product_id), int(plan_id))
    with _active_purchase_lock:
        already_running = guard_key in _active_purchase_keys
        if not already_running:
            _active_purchase_keys.add(guard_key)
    if already_running:
        await edit_or_reply(q, "⏳ Is plan ka purchase pehle se process ho raha hai. Please wait; dobara button mat dabao.", kb([back_row("orders")]))
        return
    try:
        await _purchase_plan_impl(q, user, product_id, plan_id)
    finally:
        with _active_purchase_lock:
            _active_purchase_keys.discard(guard_key)


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user):
        await update.message.reply_text("⛔ Admin access nahi hai.")
        return
    rows = [
        [InlineKeyboardButton("📥 Import Arnav Products", callback_data="admin_import")],
        [InlineKeyboardButton("➕ Add New Panel", callback_data="admin_add_panel")],
        [InlineKeyboardButton("🛠️ Manage Panels", callback_data="admin_manage")],
        [InlineKeyboardButton("➕ Add Plan", callback_data="admin_add_plan")],
        [InlineKeyboardButton("✏️ Edit Plan / Price", callback_data="admin_edit_plan")],
        [InlineKeyboardButton("🗑️ Delete Plan", callback_data="admin_delete_plan")],
        [InlineKeyboardButton("👥 Customers", callback_data="admin_customers")],
        [InlineKeyboardButton("🤝 Manage Resellers", callback_data="admin_resellers")],
        [InlineKeyboardButton("➕ Add Wallet Balance", callback_data="admin_wallet_add")],
        [InlineKeyboardButton("➖ Deduct Wallet Balance", callback_data="admin_wallet_deduct")],
        [InlineKeyboardButton("💳 Payments", callback_data="admin_payments")],
        [InlineKeyboardButton("♻️ Recover Paid Payments", callback_data="admin_recover_payments")],
        [InlineKeyboardButton("📦 Orders", callback_data="admin_orders")],
        [InlineKeyboardButton("📊 Arnav Account / Status", callback_data="arnav_info")],
        [InlineKeyboardButton("🧾 Arnav Transactions", callback_data="arnav_transactions")],
        [InlineKeyboardButton("📜 Arnav API Logs", callback_data="arnav_logs")],
        [InlineKeyboardButton("📦 Arnav Orders", callback_data="arnav_orders")],
        back_row(),
    ]
    await update.message.reply_text(
        "⚙️ ADMIN PANEL\nPanels aur prices yahan se manage karo:",
        reply_markup=kb(rows),
    )


async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    d, user = q.data, q.from_user
    # Old Telegram callback queries can expire; ignore them safely.
    try:
        await q.answer()
    except BadRequest as exc:
        if "Query is too old" in str(exc) or "query id is invalid" in str(exc):
            log.info("Ignoring expired callback query: %s", d)
            return
        raise
    try:
        if d == "home":
            await edit_or_reply(q, "🔥 BHULLARCHEATS MENU", main_keyboard(user))
        elif d == "admin_resellers":
            if not is_admin(user): return
            settings = await asyncio.to_thread(load_bot_settings)
            resellers = settings.get("resellers", [])
            rows = [[InlineKeyboardButton(f"👤 {r.get('name','Reseller')} ({r.get('telegram_id')})", callback_data=f"reseller_manage:{r.get('telegram_id')}")] for r in resellers]
            rows.append([InlineKeyboardButton("➕ ADD RESELLER", callback_data="reseller_add")])
            rows.append(back_row("admin"))
            await edit_or_reply(q, "🤝 RESELLER MANAGEMENT\nReseller select karke account, prices ya access manage karo.", kb(rows))
        elif d.startswith("reseller_manage:"):
            if not is_admin(user): return
            rid = int(d.split(":", 1)[1])
            settings = await asyncio.to_thread(load_bot_settings)
            record = next((r for r in settings.get("resellers", []) if str(r.get("telegram_id")) == str(rid)), None)
            if not record:
                await edit_or_reply(q, "Reseller nahi mila.", kb([back_row("admin_resellers")]))
                return
            rows = [
                [InlineKeyboardButton("💰 MANAGE RESELLER PRICES", callback_data=f"admin_resprice_products:{rid}")],
                [InlineKeyboardButton("👤 VIEW RESELLER ACCOUNT", callback_data=f"admin_reseller_account:{rid}")],
                [InlineKeyboardButton("❌ REMOVE RESELLER", callback_data=f"reseller_remove:{rid}")],
                back_row("admin_resellers")
            ]
            await edit_or_reply(q, f"🤝 RESELLER: {record.get('name','-')}\nTelegram ID: {rid}\nChoose admin action:", kb(rows))
        elif d.startswith("admin_reseller_account:"):
            if not is_admin(user): return
            rid = int(d.split(":", 1)[1])
            settings = await asyncio.to_thread(load_bot_settings)
            record = next((r for r in settings.get("resellers", []) if str(r.get("telegram_id")) == str(rid)), None)
            if not record:
                await edit_or_reply(q, "Reseller nahi mila.", kb([back_row("admin_resellers")]))
                return
            bal = await asyncio.to_thread(wallet, rid)
            orders = await asyncio.to_thread(sb_get, "orders", {"telegram_id": f"eq.{rid}", "select": "id,status,amount", "limit": "200"})
            spent = sum((Decimal(str(o.get("amount", 0))) for o in orders if o.get("status") == "success"), Decimal("0"))
            await edit_or_reply(q, f"👤 RESELLER ACCOUNT\nName: {record.get('name','-')}\nTelegram ID: {rid}\nWallet: {money(bal)}\nTotal orders: {len(orders)}\nTotal spent: {money(spent)}\nCustom prices: {len(record.get('prices') or {})}", kb([back_row(f"reseller_manage:{rid}")]))
        elif d.startswith("admin_resprice_products:"):
            if not is_admin(user): return
            rid = int(d.split(":", 1)[1])
            products = await asyncio.to_thread(sb_get, "products", {"select": "id,name", "active": "eq.true", "order": "id.asc", "limit": "200"})
            rows = [[InlineKeyboardButton(p["name"][:38], callback_data=f"admin_resprice_plans:{rid}:{p['id']}")] for p in products]
            rows.append(back_row(f"reseller_manage:{rid}"))
            await edit_or_reply(q, f"💰 RESELLER PRICE MANAGEMENT\nReseller ID: {rid}\nPanel select karo:", kb(rows))
        elif d.startswith("admin_resprice_plans:"):
            if not is_admin(user): return
            _, _, rid, pid = d.split(":", 3)
            rid, pid = int(rid), int(pid)
            plans = await asyncio.to_thread(sb_get, "plans", {"product_id": f"eq.{pid}", "active": "eq.true", "select": "id,plan_name,selling_price", "order": "id.asc"})
            settings = await asyncio.to_thread(load_bot_settings)
            rec = next((r for r in settings.get("resellers", []) if str(r.get("telegram_id")) == str(rid)), None)
            if not rec:
                await edit_or_reply(q, "Reseller nahi mila.", kb([back_row("admin_resellers")]))
                return
            prices = rec.get("prices") or {}
            rows = [[InlineKeyboardButton(f"{x['plan_name'][:22]} — {money(prices.get(str(x['id']), x['selling_price']))}", callback_data=f"admin_resprice_set:{rid}:{x['id']}")] for x in plans]
            rows.append(back_row(f"admin_resprice_products:{rid}"))
            await edit_or_reply(q, "Plan choose karo. Yahan set ki gayi price sirf isi reseller ke customers ko dikhegi:", kb(rows))
        elif d.startswith("admin_resprice_set:"):
            if not is_admin(user): return
            _, _, rid, plan_id = d.split(":", 3)
            rid, plan_id = int(rid), int(plan_id)
            plan = await asyncio.to_thread(sb_get, "plans", {"id": f"eq.{plan_id}", "select": "id,plan_name,selling_price,product_id", "limit": "1"})
            if not plan: raise ValueError("Plan nahi mila")
            context.user_data["action"] = f"admin_resprice_set:{rid}:{plan_id}"
            await edit_or_reply(q, f"💰 {plan[0]['plan_name']}\nDefault price: {money(plan[0]['selling_price'])}\nReseller ID: {rid}\nNew customer selling price bhejo (₹1 ya usse zyada).", kb([back_row(f"admin_resprice_plans:{rid}:{plan[0]['product_id']}")]))
        elif d == "reseller_add":
            if not is_admin(user): return
            context.user_data["action"] = "reseller_add"
            await edit_or_reply(q, "Telegram ID | Name bhejo. Example:\n123456789 | Rahul", kb([back_row("admin_resellers")]))
        elif d.startswith("reseller_remove:"):
            if not is_admin(user): return
            rid = int(d.split(":")[1])
            settings = await asyncio.to_thread(load_bot_settings)
            settings["resellers"] = [r for r in settings.get("resellers", []) if int(r.get("telegram_id", 0)) != rid]
            await asyncio.to_thread(save_bot_settings, settings)
            await edit_or_reply(q, f"✅ Reseller {rid} removed.", kb([back_row("admin_resellers")]))
        elif d == "reseller_panel":
            settings = await asyncio.to_thread(load_bot_settings)
            allowed = any(str(r.get("telegram_id")) == str(user.id) for r in settings.get("resellers", []))
            if not allowed:
                await edit_or_reply(q, "⛔ Reseller access nahi hai.", kb([back_row("home")]))
            else:
                await edit_or_reply(q, "🏪 RESELLER PANEL\n\nYahan se products buy karein aur apna reseller account / orders dekhein. Price aur account settings sirf Admin manage karega.", kb([[InlineKeyboardButton("🛒 SHOP", callback_data="products")], [InlineKeyboardButton("👤 MY RESELLER ACCOUNT", callback_data="reseller_account")], [InlineKeyboardButton("📦 MY ORDERS", callback_data="orders")], back_row()]))
        elif d == "reseller_account":
            record = await asyncio.to_thread(reseller_record, user.id)
            if not record:
                await edit_or_reply(q, "⛔ Reseller access nahi hai.", kb([back_row("home")]))
            else:
                bal = await asyncio.to_thread(wallet, user.id)
                orders = await asyncio.to_thread(sb_get, "orders", {"telegram_id": f"eq.{user.id}", "select": "id,status,amount", "limit": "200"})
                spent = sum((Decimal(str(o.get("amount", 0))) for o in orders if o.get("status") == "success"), Decimal("0"))
                await edit_or_reply(q, f"👤 RESELLER ACCOUNT\nName: {record.get('name','-')}\nTelegram ID: {user.id}\nWallet: {money(bal)}\nTotal orders: {len(orders)}\nTotal spent: {money(spent)}\nCustom prices: {len(record.get('prices') or {})}", kb([back_row("reseller_panel")]))
        elif d in ("lucky_wheel", "referral", "share", "tutorial"):
            msg = {"lucky_wheel":"🎁 Lucky Wheel abhi coming soon hai.", "referral":"👥 Referral program abhi coming soon hai.", "share":"📤 Share Bhullarcheats with friends: https://t.me/Bhullarcheat", "tutorial":"🎓 Tutorial abhi update ho raha hai."}[d]
            await edit_or_reply(q, msg, kb([back_row("home")]))
        elif d == "products": await show_products(q)
        elif d.startswith("prod:"): await show_product(q, int(d.split(":")[1]), user)
        elif d == "account": await account(q, user)
        elif d == "orders": await show_orders(q, user)
        elif d == "keys": await show_keys(q, user)
        elif d == "funds": await funds(q)
        elif d == "support":
            settings = await asyncio.to_thread(load_bot_settings)
            support_url = str(settings.get("support_url") or DEFAULT_SUPPORT_URL).strip()
            support_text = str(settings.get("support_text") or SUPPORT)
            support_url = support_url or DEFAULT_SUPPORT_URL
            rows = [[InlineKeyboardButton("💬 CHAT WITH SUPPORT", url=support_url)]]
            rows.append(back_row())
            await edit_or_reply(q, f"📞 SUPPORT\n{support_text}\n\nNeeche button se direct message karein." if support_url else f"📞 Support: {support_text}", kb(rows))
        elif d.startswith("keymanage:"):
            order_id=int(d.split(":")[1])
            own=sb_get("orders", {"id":f"eq.{order_id}","telegram_id":f"eq.{user.id}","select":"license_key,status","limit":"1"})
            if not own or own[0].get("status") != "success" or not own[0].get("license_key"):
                await edit_or_reply(q,"Key/order available nahi hai.",kb([back_row("keys")]))
            else:
                key=own[0]["license_key"]
                options=await asyncio.to_thread(arnav_reset_options,key)
                products=options.get("products",[])
                context.user_data["manage_key"]=key
                if not products:
                    await edit_or_reply(q,"Is key ke liye reset service available nahi hai.",kb([back_row("keys")]))
                else:
                    rows=[]
                    for item in products:
                        api_id=str(item.get("id")); actions=item.get("actions",[])
                        context.user_data.setdefault("reset_products",{})[api_id]=item
                        for act in actions:
                            rows.append([InlineKeyboardButton(f"{item.get('name',api_id)} — {act.upper()}",callback_data=f"keyact:{api_id}:{act}")])
                    rows.append(back_row("keys"))
                    await edit_or_reply(q,f"⚙️ KEY MANAGEMENT\nProduct: {options.get('product_name','-')}\nResets used today: {options.get('used_today',0)}/{options.get('limit',10)}\nAction choose karo:",kb(rows))
        elif d.startswith("keyact:"):
            _,api_id,act=d.split(":",2)
            item=context.user_data.get("reset_products",{}).get(api_id,{})
            if act not in item.get("actions",[]): raise ValueError("Unsupported key action")
            if item.get("requires_password"):
                context.user_data["action"]=f"keypassword:{api_id}:{act}"
                await edit_or_reply(q,"Is key ka password bhejo:",kb([back_row("keys")]))
            else:
                result=await asyncio.to_thread(arnav_reset,context.user_data.get("manage_key"),api_id,act)
                await edit_or_reply(q,f"✅ {result.get('message','Request complete')}\nUsed today: {result.get('used_today','-')} | Limit: {result.get('limit','-')}\n{json.dumps(result.get('details'),ensure_ascii=False) if act=='details' and result.get('details') else ''}",kb([back_row("keys")]))
        elif d == "arnav_info":
            if not is_admin(user): return
            me,status=await asyncio.gather(asyncio.to_thread(arnav_me),asyncio.to_thread(arnav_status))
            ann=status.get("announcement") or {}
            await edit_or_reply(q,f"ARNAV ACCOUNT\nUser: {me.get('username','-')}\nBalance: {money(me.get('balance',0))} {me.get('currency','INR')}\nAPI enabled: {me.get('api_access_enabled')}\nMaintenance: {status.get('maintenance')}\nReason: {status.get('maintenance_reason') or '-'}\nAnnouncement: {ann.get('title','')} {ann.get('message','')}",kb([back_row("admin")]))
        elif d == "arnav_transactions":
            if not is_admin(user): return
            data=await asyncio.to_thread(arnav_transactions); items=data.get("transactions",[])
            text="ARNAV TRANSACTIONS\n\n"+("\n".join(f"{x.get('created_at')} | {x.get('type')} | {x.get('status')} | {money(x.get('amount_inr',0))} | {x.get('description','')}" for x in items[:20]) or "No transactions")
            await edit_or_reply(q,text[:4000],kb([back_row("admin")]))
        elif d == "arnav_logs":
            if not is_admin(user): return
            data=await asyncio.to_thread(arnav_logs,50); summary=data.get("summary",{}); logs=data.get("recent_logs",[])
            text=f"ARNAV API LOGS\nTotal: {summary.get('total_calls')} | 24h: {summary.get('calls_24h')} | Success: {summary.get('success_rate_24h')}% | Avg ms: {summary.get('avg_latency_ms')}\n\n"+"\n".join(f"{x.get('method')} {x.get('endpoint')} => {x.get('status_code')} {x.get('error_detail') or ''}" for x in logs[:15])
            await edit_or_reply(q,text[:4000],kb([back_row("admin")]))
        elif d == "arnav_orders":
            if not is_admin(user): return
            data=await asyncio.to_thread(arnav_orders,"all",20,0); items=data.get("orders",[])
            rows=[]
            for x in items[:20]:
                oid=x.get("order_id") or x.get("id")
                rows.append([InlineKeyboardButton(f"{str(oid)[:18]} | {str(x.get('status',''))[:12]}",callback_data=f"arnav_order:{oid}")])
            rows.append(back_row("admin"))
            text="ARNAV ORDERS\nOrder select karo details/keys dekhne ke liye:"
            await edit_or_reply(q,text,kb(rows))
        elif d.startswith("arnav_order:"):
            if not is_admin(user): return
            oid=d.split(":",1)[1]
            data=await asyncio.to_thread(arnav_order,oid)
            body=data.get("order",data.get("data",data))
            keys=body.get("keys",[]) if isinstance(body,dict) else []
            key_text="\n".join(str(k.get("key") or k.get("license_key") or k) if isinstance(k,dict) else str(k) for k in keys)
            text=f"ARNAV ORDER {oid}\nStatus: {body.get('status','-')}\nProduct: {body.get('product_name','-')}\nPlan: {body.get('plan','-')}\nAmount: {money(body.get('amount',0))}\n\nKEYS:\n{key_text or body.get('key_text') or 'No keys returned'}"
            await edit_or_reply(q,text[:4000],kb([back_row("arnav_orders")]))
        elif d == "admin":
            if is_admin(user): await admin_panel(q)
        elif d.startswith("fundamt:"):
            await make_payment(q, user, Decimal(d.split(":")[1]))
        elif d == "fundcustom":
            context.user_data["action"] = "fundcustom"
            await edit_or_reply(q, "₹50 se ₹10,000 tak amount bhejo:", kb([back_row("funds")]))
        elif d == "admin_manage":
            if not is_admin(user): return
            products = sb_get("products", {"select": "id,name,active", "order": "id.asc", "limit": "200"})
            rows = [[InlineKeyboardButton(f"{'🟢' if p.get('active') else '⚫'} {p['name'][:38]}", callback_data=f"manageprod:{p['id']}")] for p in products]
            rows.append(back_row("admin"))
            await edit_or_reply(q, "🛠️ MANAGE PANELS\n🟢 Active | ⚫ Hidden\nPanel select karo:", kb(rows))
        elif d.startswith("manageprod:"):
            if not is_admin(user): return
            pid = int(d.split(":")[1])
            found = sb_get("products", {"id": f"eq.{pid}", "select": "*", "limit": "1"})
            if not found:
                await edit_or_reply(q, "Panel nahi mila.", kb([back_row("admin_manage")]))
                return
            p = found[0]
            status = "Active" if p.get("active") else "Hidden"
            toggle_label = "🙈 Hide Panel" if p.get("active") else "👁️ Show Panel"
            rows = [
                [InlineKeyboardButton("✏️ Edit Panel Name", callback_data=f"editname:{pid}")],
                [InlineKeyboardButton(toggle_label, callback_data=f"toggleprod:{pid}")],
                [InlineKeyboardButton("➕ Add Plan", callback_data=f"addplan:{pid}")],
                [InlineKeyboardButton("🗑️ Delete Panel", callback_data=f"deleteprod:{pid}")],
                back_row("admin_manage")
            ]
            await edit_or_reply(q, f"📦 {p['name']}\nStatus: {status}\nPanel ID: {pid}", kb(rows))
        elif d.startswith("editname:"):
            if not is_admin(user): return
            pid = int(d.split(":")[1])
            context.user_data["action"] = f"editname:{pid}"
            await edit_or_reply(q, "Panel ka naya naam bhejo:", kb([back_row(f"manageprod:{pid}")]))
        elif d.startswith("toggleprod:"):
            if not is_admin(user): return
            pid = int(d.split(":")[1])
            found = sb_get("products", {"id": f"eq.{pid}", "select": "active", "limit": "1"})
            if not found: raise ValueError("Panel not found")
            new_status = not bool(found[0].get("active"))
            sb_patch("products", {"id": f"eq.{pid}"}, {"active": new_status})
            await edit_or_reply(q, "✅ Panel shown in store." if new_status else "✅ Panel hidden from store.", kb([back_row(f"manageprod:{pid}")]))
        elif d.startswith("deleteprod:"):
            if not is_admin(user): return
            pid = int(d.split(":")[1])
            # Soft delete: old orders and keys remain untouched.
            sb_patch("products", {"id": f"eq.{pid}"}, {"active": False})
            sb_patch("plans", {"product_id": f"eq.{pid}"}, {"active": False})
            await edit_or_reply(q, "✅ Panel aur uske plans store se remove kar diye. Purane orders/keys safe hain.", kb([back_row("admin_manage")]))
        elif d == "admin_add_panel":
            if not is_admin(user): return
            context.user_data["action"] = "admin_add_panel"
            await edit_or_reply(q, "Panel add karne ke liye bhejo:\nPanel Name | Arnav PID (optional)\nExample: Free Fire VIP | 42\nPID nahi hai to sirf panel name bhejo.", kb([back_row("admin")]))
        elif d == "admin_add_plan":
            if not is_admin(user): return
            products = sb_get("products", {"select": "id,name", "active": "eq.true", "order": "id.asc", "limit": "200"})
            rows = [[InlineKeyboardButton(p["name"][:40], callback_data=f"addplan:{p['id']}")] for p in products]
            rows.append(back_row("admin"))
            await edit_or_reply(q, "Kis panel mein plan add karna hai?", kb(rows))
        elif d.startswith("addplan:"):
            if not is_admin(user): return
            pid = int(d.split(":")[1])
            context.user_data["action"] = f"addplan:{pid}"
            await edit_or_reply(q, "Plan aur apni selling price bhejo:\nPlan Name | Selling Price\nExample: 1 Day | 150", kb([back_row(f"manageprod:{pid}")]))
        elif d == "admin_edit_plan":
            if not is_admin(user): return
            products = sb_get("products", {"select": "id,name", "active": "eq.true", "order": "id.asc", "limit": "200"})
            rows = [[InlineKeyboardButton(p["name"][:40], callback_data=f"editplans:{p['id']}")] for p in products]
            rows.append(back_row("admin"))
            await edit_or_reply(q, "Price edit karne ke liye panel select karo:", kb(rows))
        elif d.startswith("editplans:"):
            if not is_admin(user): return
            pid = int(d.split(":")[1])
            plans = sb_get("plans", {"product_id": f"eq.{pid}", "active": "eq.true", "select": "*", "order": "id.asc"})
            rows = [[InlineKeyboardButton(f"{x['plan_name'][:28]} — {money(x['selling_price'])}", callback_data=f"setprice:{x['id']}")] for x in plans]
            rows.insert(0, [InlineKeyboardButton("📝 MANAGE ALL PRICES (ONE MESSAGE)", callback_data=f"bulkprices:{pid}")])
            rows.append(back_row("admin_edit_plan"))
            await edit_or_reply(q, "Plan select karo ya ek hi message mein is panel ke sabhi prices update karo:", kb(rows))
        elif d.startswith("bulkprices:"):
            if not is_admin(user): return
            pid = int(d.split(":")[1])
            plans = sb_get("plans", {"product_id": f"eq.{pid}", "active": "eq.true", "select": "id,plan_name,selling_price", "order": "id.asc"})
            if not plans:
                await edit_or_reply(q, "Is panel mein active plans nahi hain.", kb([back_row(f"editplans:{pid}")]))
                return
            context.user_data["action"] = f"bulkprices:{pid}"
            template = "\n".join(f"{x['plan_name']} | {x['selling_price']}" for x in plans)
            prompt = (
                "📝 MANAGE ALL PRICES\n\n"
                "Neeche sabhi plans ki prices ek saath edit karke EK message mein bhejo.\n"
                "Format: Plan Name | New Price\n\n"
                f"{template}\n\n"
                "Sirf jis plan ki price badalni hai uski line bhejo; baaki plans same rahenge. "
                "Saare plans bhi ek saath update kar sakte ho. Example: 1 Day | 99"
            )
            await edit_or_reply(q, prompt, kb([back_row(f"editplans:{pid}")]))
        elif d == "admin_delete_plan":
            if not is_admin(user): return
            products = sb_get("products", {"select": "id,name", "active": "eq.true", "order": "id.asc", "limit": "200"})
            rows = [[InlineKeyboardButton(p["name"][:40], callback_data=f"delplans:{p['id']}")] for p in products]
            rows.append(back_row("admin"))
            await edit_or_reply(q, "Kis panel ka plan delete karna hai?", kb(rows))
        elif d == "noop":
            # Plan label button: intentionally does nothing; the adjacent REMOVE button acts on that plan.
            return
        elif d.startswith("delplans:"):
            if not is_admin(user): return
            pid = int(d.split(":")[1])
            plans = sb_get("plans", {"product_id": f"eq.{pid}", "active": "eq.true", "select": "*", "order": "id.asc"})
            rows = []
            for x in plans:
                rows.append([
                    InlineKeyboardButton(f"{x['plan_name'][:22]} — {money(x['selling_price'])}", callback_data="noop"),
                    InlineKeyboardButton("❌ REMOVE", callback_data=f"deleteplan:{pid}:{x['id']}")
                ])
            rows.append(back_row("admin_delete_plan"))
            await edit_or_reply(q, "🗑️ DELETE PLANS\nHar plan ke saamne REMOVE dabao:", kb(rows))
        elif d.startswith("deleteplan:"):
            if not is_admin(user): return
            parts = d.split(":")
            if len(parts) != 3:
                await edit_or_reply(q, "Invalid plan selection.", kb([back_row("admin_delete_plan")]))
                return
            pid, plan_id = int(parts[1]), int(parts[2])
            # Only deactivate the selected plan within the selected panel.
            found = sb_get("plans", {"id": f"eq.{plan_id}", "product_id": f"eq.{pid}", "select": "id", "limit": "1"})
            if found:
                sb_patch("plans", {"id": f"eq.{plan_id}", "product_id": f"eq.{pid}"}, {"active": False})
            plans = sb_get("plans", {"product_id": f"eq.{pid}", "active": "eq.true", "select": "*", "order": "id.asc"})
            rows = []
            for x in plans:
                rows.append([
                    InlineKeyboardButton(f"{x['plan_name'][:22]} — {money(x['selling_price'])}", callback_data="noop"),
                    InlineKeyboardButton("❌ REMOVE", callback_data=f"deleteplan:{pid}:{x['id']}")
                ])
            rows.append(back_row("admin_delete_plan"))
            status = "✅ Selected plan removed." if found else "⚠️ Plan pehle hi remove ho chuka hai."
            await edit_or_reply(q, status + "\n\n🗑️ DELETE PLANS\nBaaki plans ke saamne REMOVE dabao:", kb(rows))
        elif d == "admin_import":
            if not is_admin(user): return
            remote = await asyncio.to_thread(arnav_products_cached, True)
            added = 0
            for p in remote:
                pid = int(p.get("pid") or p.get("id") or 0)
                name = p.get("product_name") or p.get("name") or "Product"
                existing = sb_get("products", {"arnav_pid": f"eq.{pid}", "select": "id", "limit": "1"}) if pid else []
                if existing:
                    local_product_id=existing[0]["id"]
                    sb_patch("products", {"id":f"eq.{local_product_id}"}, {"name":name,"active":True})
                else:
                    newp = sb_post("products", {"arnav_pid": pid or None, "name": name,
                                                "description": p.get("description", ""), "active": True})[0]
                    local_product_id=newp["id"]
                    added += 1
                # Exact plan string from supplier is stored unchanged in plan_name.
                for pl in p.get("durations", p.get("plans", [])):
                    if not isinstance(pl, dict): continue
                    label = pl.get("plan") or pl.get("duration")
                    if not label: continue
                    existing_plan=sb_get("plans", {"product_id":f"eq.{local_product_id}","plan_name":f"eq.{label}","select":"id,selling_price","limit":"1"})
                    if existing_plan:
                        sb_patch("plans", {"id":f"eq.{existing_plan[0]['id']}"}, {"active":True})
                    else:
                        price = pl.get("reseller_price", pl.get("price", 0))
                        sb_post("plans", {"product_id": local_product_id, "plan_name": label,
                                          "selling_price": float(price), "active": True})
            await edit_or_reply(q, f"✅ Import complete. New products: {added}\nPrices imported from reseller as starting prices. Edit selling prices before launch.", kb([back_row("admin")]))
        elif d == "admin_add":
            if not is_admin(user): return
            context.user_data["action"] = "admin_add"
            await edit_or_reply(q, "Format bhejo:\nProduct Name | Plan Name | Selling Price | Arnav PID (optional)", kb([back_row("admin")]))
        elif d in ("admin_edit", "admin_delete"):
            if not is_admin(user): return
            products = get_catalog()
            rows = [[InlineKeyboardButton(p["name"][:40], callback_data=f"{'aedit' if d=='admin_edit' else 'adel'}:{p['id']}")] for p in products]
            rows.append(back_row("admin"))
            await edit_or_reply(q, "Product select karo:", kb(rows))
        elif d.startswith("aedit:"):
            if not is_admin(user): return
            pid = int(d.split(":")[1])
            plans = sb_get("plans", {"product_id": f"eq.{pid}", "active": "eq.true", "select": "*"})
            rows = [[InlineKeyboardButton(f"{x['plan_name']} — {money(x['selling_price'])}", callback_data=f"setprice:{x['id']}")] for x in plans]
            rows.append(back_row("admin"))
            await edit_or_reply(q, "Plan select karo:", kb(rows))
        elif d.startswith("setprice:"):
            if not is_admin(user): return
            context.user_data["action"] = f"setprice:{int(d.split(':')[1])}"
            await edit_or_reply(q, "Naya selling price bhejo (numbers only):", kb([back_row("admin")]))
        elif d.startswith("adel:"):
            if not is_admin(user): return
            pid = int(d.split(":")[1])
            sb_patch("products", {"id": f"eq.{pid}"}, {"active": False})
            await edit_or_reply(q, "✅ Product hidden from store.", kb([back_row("admin")]))
        elif d in ("admin_wallet_add", "admin_wallet_deduct"):
            if not is_admin(user): return
            context.user_data["action"] = d
            mode = "ADD" if d == "admin_wallet_add" else "DEDUCT"
            await edit_or_reply(q, f"{mode} WALLET\nCustomer Telegram ID aur amount bhejo is format mein:\n123456789 | 100\n\nReason optional hai: ID | amount | reason", kb([back_row("admin")]))
        elif d == "admin_customers":
            if not is_admin(user): return
            rows = sb_get("customers", {"select": "telegram_id,name,wallet_balance", "order": "created_at.desc", "limit": "20"})
            await edit_or_reply(q, "👥 CUSTOMERS\n" + ("\n".join(f"{x['name']} | {x['telegram_id']} | {money(x['wallet_balance'])}" for x in rows) if rows else "No customers"), kb([back_row("admin")]))
        elif d == "admin_payments":
            if not is_admin(user): return
            rows = sb_get("payments", {"select": "gateway_order_id,telegram_id,amount,status,credited,utr,transaction_id", "order": "id.desc", "limit": "20"})
            await edit_or_reply(q, "💳 PAYMENTS\n" + ("\n\n".join(f"Order: {x['gateway_order_id']}\nUser: {x['telegram_id']} | {money(x['amount'])}\nStatus: {x['status']} | credited={x['credited']}\nUTR: {x.get('utr') or x.get('transaction_id') or '-'}" for x in rows) if rows else "No payments"), kb([back_row("admin")]))
        elif d == "admin_recover_payments":
            if not is_admin(user): return
            await edit_or_reply(q, "⏳ FamGateway se purane pending payments verify kar raha hoon…", kb([back_row("admin")]))
            total, credited, already, failed = await asyncio.to_thread(recover_pending_fam_payments, 50)
            report = (f"♻️ PAYMENT RECOVERY DONE\nChecked: {total}\nNew wallet credits: {len(credited)}\nAlready credited: {len(already)}\nNot verified / errors: {len(failed)}")
            if credited:
                report += "\n\nCredited orders:\n" + "\n".join(credited[:15])
            if failed:
                report += "\n\nNeeds manual gateway check:\n" + "\n".join(failed[:10])
            await edit_or_reply(q, report[:3900], kb([back_row("admin")]))
        elif d == "admin_bot_settings":
            if not is_admin(user): return
            settings = await asyncio.to_thread(load_bot_settings)
            cmds = settings.get("custom_commands", {})
            msg = ("🧩 BOT CUSTOMIZATION\n\n"
                   "Support link set: " + ("Yes" if settings.get("support_url") else "No") +
                   f"\nCustom commands: {len(cmds)}\n\n"
                   "Admin-only commands:\n"
                   "/set_support https://t.me/username\n"
                   "/addcmd offers | Your message here\n"
                   "/delcmd offers\n"
                   "/listcmd\n\n"
                   "Custom commands sirf text/link response bhejti hain; arbitrary Python/code execute nahi hota.")
            await edit_or_reply(q, msg, kb([back_row("admin")]))
        elif d == "admin_orders":
            if not is_admin(user): return
            rows = sb_get("orders", {"select": "id,telegram_id,amount,status", "order": "id.desc", "limit": "20"})
            await edit_or_reply(q, "📦 ORDERS\n" + ("\n".join(f"#{x['id']} | {x['telegram_id']} | {money(x['amount'])} | {x['status']}" for x in rows) if rows else "No orders"), kb([back_row("admin")]))
        elif d.startswith("buy:"):
            parts = d.split(":")
            if len(parts) != 3:
                raise ValueError("Invalid buy callback")
            await purchase_plan(q, user, int(parts[1]), int(parts[2]))
    except Exception:
        log.exception("Callback failed: %s", d)
        await edit_or_reply(q, "❌ Error aaya. Render Logs check karo; koi payment/key charge nahi ki gayi.", kb([back_row()]))

async def text_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    action = context.user_data.get("action")
    if not action: return
    user = update.effective_user
    if action.startswith("keypassword:"):
        try:
            _,api_id,act=action.split(":",2)
            result=await asyncio.to_thread(arnav_reset,context.user_data.get("manage_key"),api_id,act,update.message.text.strip())
            await update.message.reply_text(f"✅ {result.get('message','Request complete')}\nUsed today: {result.get('used_today','-')} | Limit: {result.get('limit','-')}")
        except Exception as exc:
            log.exception("Arnav key action failed")
            await update.message.reply_text(f"❌ Key action failed: {str(exc)[:500]}")
        finally:
            context.user_data.pop("action",None)
        return
    if action == "fundcustom":
        try:
            amount = Decimal(update.message.text.strip())
            if amount != amount.quantize(Decimal("0.01")) or amount < 50 or amount > 10000: raise ValueError()
            await update.message.reply_text("Payment order create kar raha hoon…")
            order = create_fam_order(amount, user)
            oid = str(order.get("order_id") or order.get("id") or "")
            if not oid: raise ValueError("FamGateway order ID missing")
            sb_post("payments", {"telegram_id": user.id, "gateway_order_id": oid, "amount": float(amount), "status": "pending", "credited": False})
            buttons = []
            checkout = order.get("checkout_url") or order.get("payment_url")
            if checkout: buttons.append([InlineKeyboardButton("💳 OPEN PAYMENT PAGE", url=str(checkout))])
            image_url = fam_qr_image(order)
            caption = f"💳 FAMPAY PAYMENT\nOrder: {oid}\nAmount: {money(order.get('payable_amount', amount))}\n\nQR scan karke payment karein. Wallet automatic credit sirf verification ke baad hoga."
            if image_url:
                await update.message.reply_photo(photo=image_url, caption=caption, reply_markup=kb(buttons or [[InlineKeyboardButton("⬅️ MENU", callback_data="home")]]))
            else:
                await update.message.reply_text(caption + "\nQR image response mein nahi mila; payment page open karein.", reply_markup=kb(buttons or [back_row()]))
            context.user_data.pop("action", None)
        except Exception:
            await update.message.reply_text("Valid amount ₹50–₹10,000 bhejo. Order create nahi hua.")
        return
    msg = (update.message.text or "").strip()
    if action.startswith("admin_resprice_set:"):
        if not is_admin(user):
            context.user_data.pop("action", None)
            return
        try:
            _, rid_text, plan_text = action.split(":", 2)
            rid, plan_id = int(rid_text), int(plan_text)
            price = Decimal(msg.replace(",", "").replace("₹", "").strip())
            if price <= 0 or price > Decimal("1000000"):
                raise ValueError("Price ₹1 se ₹10,00,000 ke beech honi chahiye")
            settings = await asyncio.to_thread(load_bot_settings)
            target = next((r for r in settings.get("resellers", []) if str(r.get("telegram_id")) == str(rid)), None)
            if not target:
                raise ValueError("Reseller record nahi mila")
            target.setdefault("prices", {})[str(plan_id)] = float(price)
            await asyncio.to_thread(save_bot_settings, settings)
            await update.message.reply_text(f"✅ Reseller {rid} ki selling price update ho gayi: {money(price)}", reply_markup=kb([back_row(f"admin_resprice_products:{rid}")]))
        except Exception as exc:
            await update.message.reply_text(f"❌ Price update nahi hui: {exc}")
        finally:
            context.user_data.pop("action", None)
        return
    if action == "reseller_add":
        if not is_admin(user):
            context.user_data.pop("action", None); return
        try:
            parts = [x.strip() for x in msg.split("|", 1)]
            if len(parts) != 2 or not parts[0].isdigit() or not parts[1]:
                raise ValueError("Format: Telegram ID | Name")
            settings = await asyncio.to_thread(load_bot_settings)
            entries = settings.setdefault("resellers", [])
            rid = int(parts[0])
            if any(int(r.get("telegram_id", 0)) == rid for r in entries):
                raise ValueError("Ye Telegram ID pehle se reseller hai.")
            entries.append({"telegram_id": rid, "name": parts[1][:60]})
            await asyncio.to_thread(save_bot_settings, settings)
            await update.message.reply_text(f"✅ Reseller added: {parts[1]} ({rid})")
        except Exception as exc:
            await update.message.reply_text(f"❌ {exc}")
        finally:
            context.user_data.pop("action", None)
        return
    if not is_admin(user):
        context.user_data.pop("action", None); return
    import re

    def split_admin_pair(value, *, allow_reason=False):
        """Accept pipe, slash, dash, colon, comma, or plain-space separated input."""
        value = (value or "").strip()
        # Prefer an explicit separator. Split only once so an optional reason is preserved.
        chunks = re.split(r"\s*[|｜¦│/\-–—,:;=]\s*", value, maxsplit=2)
        if len(chunks) < 2:
            # Also accept: identifier amount [reason] / plan name amount.
            m = re.match(r"^(.+?)\s+₹?([0-9][0-9,]*(?:\.[0-9]{1,2})?)(?:\s+(.*))?$", value)
            if m:
                chunks = [m.group(1).strip(), m.group(2).strip()]
                if allow_reason and m.group(3):
                    chunks.append(m.group(3).strip())
        if len(chunks) < 2:
            raise ValueError("Details samajh nahi aaye. Example: 8967705774 | 50")
        return [x.strip() for x in chunks]

    def parse_amount(value, label="amount"):
        try:
            amount = Decimal(str(value).replace("₹", "").replace(",", "").strip())
        except (InvalidOperation, ValueError):
            raise ValueError(f"{label} valid number honi chahiye.")
        if not amount.is_finite() or amount <= 0 or amount != amount.quantize(Decimal("0.01")):
            raise ValueError(f"{label} 0 se zyada valid amount honi chahiye.")
        return amount

    try:
        if action.startswith("editname:"):
            pid = int(action.split(":")[1])
            if not msg or len(msg) > 80: raise ValueError("Invalid panel name")
            sb_patch("products", {"id": f"eq.{pid}"}, {"name": msg})
            await update.message.reply_text(f"✅ Panel name updated: {msg}")
        elif action == "admin_add_panel":
            parts = [x.strip() for x in msg.split("|", 1)]
            if not parts[0] or len(parts[0]) > 80: raise ValueError("Invalid panel name")
            arnav_pid = int(parts[1]) if len(parts) == 2 and parts[1] else None
            sb_post("products", {"name": parts[0], "arnav_pid": arnav_pid, "description": "", "active": True})
            await update.message.reply_text(f"✅ New panel added: {parts[0]}\nAb Admin Panel > Add Plan se plans aur price add karo.")
        elif action.startswith("addplan:"):
            pid = int(action.split(":")[1])
            parts = split_admin_pair(msg)
            if len(parts) < 2 or not parts[0]: raise ValueError("Use Plan Name | Selling Price")
            amount = parse_amount(parts[1], "Selling price")
            sb_post("plans", {"product_id": pid, "plan_name": parts[0], "selling_price": float(amount), "active": True})
            await update.message.reply_text(f"✅ Plan added: {parts[0]} — {money(amount)}")
        elif action in ("admin_wallet_add", "admin_wallet_deduct"):
            parts = split_admin_pair(msg, allow_reason=True)
            target_id = int(re.sub(r"\D", "", parts[0]))
            if target_id <= 0: raise ValueError("Valid Telegram ID bhejo.")
            amount = parse_amount(parts[1], "Amount")
            reason = parts[2] if len(parts) >= 3 and parts[2] else "Admin adjustment"
            # The DB RPC performs the balance change and ledger insert in one transaction.
            rpc = requests.post(f"{SB_URL}/rest/v1/rpc/admin_adjust_wallet",
                headers=sb_headers("return=minimal"),
                json={"p_telegram_id": target_id, "p_amount": float(amount),
                      "p_type": "credit" if action == "admin_wallet_add" else "debit",
                      "p_description": reason}, timeout=20)
            rpc.raise_for_status()
            await update.message.reply_text(f"✅ Wallet updated for {target_id}: {money(amount)} ({'Added' if action == 'admin_wallet_add' else 'Deducted'}).")
        elif action == "admin_add":
            parts = [x.strip() for x in msg.split("|")]
            if len(parts) not in (3,4): raise ValueError()
            name, plan, price = parts[:3]
            pid = int(parts[3]) if len(parts)==4 and parts[3] else None
            amount = Decimal(price)
            if amount <= 0: raise ValueError()
            p = sb_post("products", {"name": name, "arnav_pid": pid, "description": "", "active": True})[0]
            sb_post("plans", {"product_id": p["id"], "plan_name": plan, "selling_price": float(amount), "active": True})
            await update.message.reply_text(f"✅ Added {name} — {plan} {money(amount)}")
        elif action.startswith("bulkprices:"):
            pid = int(action.split(":")[1])
            plans = sb_get("plans", {"product_id": f"eq.{pid}", "active": "eq.true", "select": "id,plan_name,selling_price", "order": "id.asc"})
            import re

            def clean_plan_name(value):
                # Ignore case, repeated spaces, and a display-price suffix such as " - ₹35".
                value = str(value or "").strip()
                value = re.sub(r"\s*[-–—]\s*₹?\s*\d+(?:[.,]\d+)?\s*$", "", value)
                return " ".join(value.casefold().split())

            by_name = {}
            for plan in plans:
                full_name = clean_plan_name(plan.get("plan_name"))
                if full_name:
                    by_name.setdefault(full_name, []).append(plan)

            submitted = {}
            for line in msg.splitlines():
                line = line.strip()
                if not line:
                    continue
                # Accept Plan Name | 75, Plan Name - 75, Plan Name: 75,
                # Plan Name / 75, and Plan Name 75. Match the final numeric price.
                match = re.match(r"^(.+?)\s*(?:[|｜¦│/:=,;–—-]\s*|\s+)₹?([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*$", line)
                if not match:
                    raise ValueError("Har line mein plan name aur new price likho. Example: 1 Day - 65")
                name, price_text = match.group(1).strip(), match.group(2).strip()
                key = clean_plan_name(name)
                if not key:
                    raise ValueError("Plan name khaali hai. Format: Plan Name | New Price")
                matches = by_name.get(key, [])
                if not matches:
                    raise ValueError(f"Unknown plan: {name}. Bot ke diye hue plan name ko use karo.")
                if len(matches) > 1:
                    raise ValueError(f"Plan name duplicate/ambiguous hai: {name}. Exact full plan name bhejo.")
                plan_id = matches[0]["id"]
                if plan_id in submitted:
                    raise ValueError(f"Duplicate plan: {name}")
                try:
                    amount = parse_amount(price_text, f"{name} ki price")
                except (InvalidOperation, ValueError) as exc:
                    raise ValueError(f"{name} ki price valid number honi chahiye. Example: {name} - 65") from exc
                submitted[plan_id] = (name, amount)

            if not submitted:
                raise ValueError("Koi price nahi mili. Example: 1 Day | 65")

            # Only submitted plans are changed; omitted plans keep their current prices.
            # All input is validated before making any database change.
            for plan_id, (name, amount) in submitted.items():
                sb_patch("plans", {"id": f"eq.{plan_id}"}, {"selling_price": float(amount)})
            await update.message.reply_text(
                f"✅ {len(submitted)} plan price(s) successfully update ho gayi. "
                "Baaki plans ki prices same rahengi."
            )
        elif action.startswith("setprice:"):
            plan_id = int(action.split(":")[1])
            amount = Decimal(msg.replace("₹", "").replace(",", "").strip())
            if amount <= 0 or amount != amount.quantize(Decimal("0.01")): raise ValueError()
            sb_patch("plans", {"id": f"eq.{plan_id}"}, {"selling_price": float(amount)})
            await update.message.reply_text(f"✅ Selling price updated: {money(amount)}")
        else:
            await update.message.reply_text("Unknown admin action.")
    except Exception as exc:
        log.exception("Admin text action failed")
        if isinstance(exc, ValueError):
            await update.message.reply_text(f"❌ {exc}")
        else:
            await update.message.reply_text("❌ Database/server error. Koi change confirm nahi hua. Render logs check karo.")
    finally:
        context.user_data.pop("action", None)

async def set_support_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        await update.message.reply_text("⛔ Admin access nahi hai."); return
    url = " ".join(context.args).strip()
    if not (url.startswith("https://t.me/") or url.startswith("https://telegram.me/")):
        await update.message.reply_text("Use: /set_support https://t.me/yourusername"); return
    settings = await asyncio.to_thread(load_bot_settings)
    settings["support_url"] = url
    settings["support_text"] = "Customer support ke liye neeche button dabayein."
    await asyncio.to_thread(save_bot_settings, settings)
    await update.message.reply_text("✅ Support link update ho gaya.")

async def add_custom_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        await update.message.reply_text("⛔ Admin access nahi hai."); return
    raw = update.message.text.partition(" ")[2].strip()
    if "|" not in raw:
        await update.message.reply_text("Use: /addcmd offers | Your customer message"); return
    name, response = [x.strip() for x in raw.split("|", 1)]
    name = name.lstrip("/").lower()
    import re
    if not re.fullmatch(r"[a-z0-9_]{2,30}", name) or name in {"start", "admin", "set_support", "addcmd", "delcmd", "listcmd"}:
        await update.message.reply_text("Command name invalid ya reserved hai."); return
    if not response or len(response) > 3500:
        await update.message.reply_text("Response 1 se 3500 characters ka hona chahiye."); return
    settings = await asyncio.to_thread(load_bot_settings)
    commands = settings.setdefault("custom_commands", {})
    commands[name] = response
    await asyncio.to_thread(save_bot_settings, settings)
    await update.message.reply_text(f"✅ /{name} command create/update ho gayi.")

async def delete_custom_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        await update.message.reply_text("⛔ Admin access nahi hai."); return
    name = " ".join(context.args).strip().lstrip("/").lower()
    settings = await asyncio.to_thread(load_bot_settings)
    commands = settings.setdefault("custom_commands", {})
    if name not in commands:
        await update.message.reply_text("Ye custom command nahi mili."); return
    del commands[name]
    await asyncio.to_thread(save_bot_settings, settings)
    await update.message.reply_text(f"✅ /{name} delete ho gayi.")

async def list_custom_commands(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        await update.message.reply_text("⛔ Admin access nahi hai."); return
    settings = await asyncio.to_thread(load_bot_settings)
    names = sorted(settings.get("custom_commands", {}).keys())
    await update.message.reply_text("Custom commands:\n" + ("\n".join("/" + n for n in names) if names else "Abhi koi custom command nahi."))

async def custom_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not msg.text or not msg.text.startswith("/"):
        return
    command = msg.text.split()[0].split("@")[0].lstrip("/").lower()
    if command in {"start", "admin", "set_support", "addcmd", "delcmd", "listcmd"}:
        return
    try:
        settings = await asyncio.to_thread(load_bot_settings)
        response = settings.get("custom_commands", {}).get(command)
        if response:
            await msg.reply_text(str(response), disable_web_page_preview=False)
    except Exception:
        log.exception("Custom command failed: %s", command)

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.exception("Unhandled Telegram exception", exc_info=context.error)


def main():
    missing = [k for k,v in {"BOT_TOKEN":BOT_TOKEN, "RESELLER_API_KEY (or legacy API_KEY)":ARNAV_KEY, "FAMGATEWAY_API_KEY":FAM_KEY,
                             "SUPABASE_URL":SB_URL, "SUPABASE_KEY":SB_KEY}.items() if not v]
    if missing: raise RuntimeError("Missing Render environment variables: " + ", ".join(missing))
    # Validate reseller credentials and pause startup if access is disabled/revoked.
    try:
        health=arnav_health()
        me=arnav_me()
        if not me.get("api_access_enabled", True):
            raise RuntimeError("Arnav API access is disabled for this reseller account")
        st=arnav_status()
        log.info("Arnav API connected; reseller balance=%s; maintenance=%s", me.get("balance"), st.get("maintenance"))
    except Exception as exc:
        raise RuntimeError(f"Arnav API startup check failed: {exc}") from exc
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    # Keep checking pending payments in the background in case a webhook is missed
    # or arrives before the payment row has been saved to Supabase.
    threading.Thread(
        target=automatic_payment_checker,
        daemon=True,
        name="FamGateway-Auto-Checker",
    ).start()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .get_updates_read_timeout(30)
        .get_updates_write_timeout(30)
        .get_updates_connect_timeout(15)
        .get_updates_pool_timeout(15)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("set_support", set_support_command))
    app.add_handler(CommandHandler("addcmd", add_custom_command))
    app.add_handler(CommandHandler("delcmd", delete_custom_command))
    app.add_handler(CommandHandler("listcmd", list_custom_commands))
    app.add_handler(MessageHandler(filters.COMMAND, custom_command_handler))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_messages))
    app.add_error_handler(error_handler)
    log.info("Bhullarcheats started; webhook path /famgateway-webhook")
    app.run_polling()

if __name__ == "__main__":
    main()
