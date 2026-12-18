from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote
import requests

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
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
SUPPORT = os.getenv("SUPPORT_CONTACT", "Contact Admin")

# Small in-process cache: supplier catalog for 3 minutes, maintenance state for 20 seconds.
_arnav_cache_lock = threading.Lock()
_arnav_products_cache = {"at": 0.0, "items": []}
_arnav_status_cache = {"at": 0.0, "data": None}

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
    rows = [
        [InlineKeyboardButton("🛒 PRODUCTS", callback_data="products")],
        [InlineKeyboardButton("👤 MY ACCOUNT", callback_data="account"),
