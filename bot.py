import os
import signal
import random
import asyncio
import sqlite3
from datetime import datetime, timedelta
from urllib.parse import quote
from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import SessionPasswordNeededError, FloodWaitError
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TimedOut, NetworkError
from telegram.request import HTTPXRequest
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
API_ID = int(os.getenv("API_ID"))
API_HASH = os.getenv("API_HASH")
ADMIN_ID = int(os.getenv("ADMIN_ID"))
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME")
BANNER_URL = os.getenv("BANNER_URL")

# ================= PROXY CONFIG FROM .ENV =================
PROXY_HOST = os.getenv("PROXY_HOST", "").strip()
PROXY_PORT = os.getenv("PROXY_PORT", "").strip()
PROXY_USER = os.getenv("PROXY_USER", "").strip()
PROXY_PASS = os.getenv("PROXY_PASS", "").strip()

if PROXY_HOST and PROXY_PORT:
    PROXY_CONFIG = {
        "proxy_type": "http",
        "addr": PROXY_HOST,
        "port": int(PROXY_PORT),
        "rdns": True,
    }
    if PROXY_USER and PROXY_PASS:
        PROXY_CONFIG["username"] = PROXY_USER
        PROXY_CONFIG["password"] = PROXY_PASS
else:
    PROXY_CONFIG = None

MAX_ACCOUNTS = 10
MIN_INTERVAL_MIN = 10   # FloodWait se bachne ke liye min 10 min
MIN_DELAY_SEC = 10      # FloodWait se bachne ke liye min 10 sec
DEFAULT_INTERVAL = 15   # Safe default 15 min
DEFAULT_DELAY = 15      # Safe default 15 sec

conn = sqlite3.connect("adsbot.db", check_same_thread=False)
cursor = conn.cursor()
cursor.executescript(f"""
    CREATE TABLE IF NOT EXISTS all_users (
        user_id INTEGER PRIMARY KEY,
        joined_at TEXT
    );
    CREATE TABLE IF NOT EXISTS subscriptions (
        user_id INTEGER PRIMARY KEY,
        expiry_date TEXT
    );
    CREATE TABLE IF NOT EXISTS user_settings (
        user_id INTEGER PRIMARY KEY,
        ad_text TEXT DEFAULT 'Default Ad Message',
        interval_min INTEGER DEFAULT {DEFAULT_INTERVAL},
        delay_sec INTEGER DEFAULT {DEFAULT_DELAY},
        is_running INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS user_accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        phone TEXT,
        session_str TEXT
    );
""")
conn.commit()

try:
    cursor.execute(
        f"ALTER TABLE user_settings ADD COLUMN delay_sec INTEGER DEFAULT {DEFAULT_DELAY}"
    )
    conn.commit()
except sqlite3.OperationalError:
    pass

running_tasks = {}
user_states = {}
active_clients = set()


# ================= SAFE NETWORK HELPERS =================

async def safe_answer(query, text=None, show_alert=False):
    try:
        await query.answer(text=text, show_alert=show_alert)
    except Exception:
        pass


async def safe_edit_caption(query, caption, reply_markup):
    try:
        await query.edit_message_caption(
            caption=caption,
            parse_mode="HTML",
            reply_markup=reply_markup,
        )
    except Exception:
        pass


async def safe_disconnect(client):
    if not client:
        return
    try:
        await asyncio.wait_for(client.disconnect(), timeout=5.0)
    except Exception:
        pass
    finally:
        active_clients.discard(client)


async def global_error_handler(
    update: object, context: ContextTypes.DEFAULT_TYPE
):
    if isinstance(context.error, (TimedOut, NetworkError)):
        return
    print(f"Bot Error: {context.error}")


# ================= DATABASE HELPERS =================

def register_user(user_id: int):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute(
        "INSERT OR IGNORE INTO all_users (user_id, joined_at) VALUES (?, ?)",
        (user_id, now_str),
    )
    conn.commit()


def get_subscription_info(user_id: int):
    if user_id == ADMIN_ID:
        return "Lifetime (Admin)"
    cursor.execute(
        "SELECT expiry_date FROM subscriptions WHERE user_id = ?",
        (user_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    expiry = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
    now = datetime.now()
    if now < expiry:
        days_left = (expiry - now).days
        exp_fmt = expiry.strftime("%d %b %Y, %I:%M %p")
        return f"{days_left}d left ({exp_fmt})"
    else:
        cursor.execute(
            "DELETE FROM subscriptions WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()
        return None


def get_user_settings(user_id: int):
    cursor.execute(
        "SELECT ad_text, interval_min, delay_sec, is_running "
        "FROM user_settings WHERE user_id = ?",
        (user_id,),
    )
    row = cursor.fetchone()
    if not row:
        cursor.execute(
            "INSERT INTO user_settings (user_id, interval_min, delay_sec) "
            "VALUES (?, ?, ?)",
            (user_id, DEFAULT_INTERVAL, DEFAULT_DELAY),
        )
        conn.commit()
        return ("Default Ad Message", DEFAULT_INTERVAL, DEFAULT_DELAY, 0)

    ad_text, interval_min, delay_sec, is_running = row
    if interval_min is None or interval_min < MIN_INTERVAL_MIN:
        interval_min = DEFAULT_INTERVAL
    if delay_sec is None or delay_sec < MIN_DELAY_SEC:
        delay_sec = DEFAULT_DELAY
    return (ad_text, interval_min, delay_sec, is_running)


def get_user_accounts(user_id: int):
    cursor.execute(
        "SELECT id, phone, session_str "
        "FROM user_accounts WHERE user_id = ?",
        (user_id,),
    )
    return cursor.fetchall()


# ================= KEYBOARDS & CAPTIONS =================

def get_non_sub_keyboard(user_id: int):
    msg = (
        "Hello Admin, mujhe AdsBot Premium Subscription lena hai.\n"
        f"Mera User ID: {user_id}"
    )
    prefill = quote(msg)
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "💎 Buy Subscription (Plans)",
                callback_data="buy_premium",
            )
        ],
        [
            InlineKeyboardButton(
                "🔑 Generate Session String",
                callback_data="gen_session_btn",
            )
        ],
        [
            InlineKeyboardButton(
                "💬 Direct Contact Admin",
                url=f"https://t.me/{ADMIN_USERNAME}?text={prefill}",
            )
        ],
    ])


def get_plans_keyboard(user_id: int):
    plans = [
        ("⚡ 1 Day — ₹5", "1 Day (₹5)"),
        ("📅 7 Days — ₹35", "7 Days (₹35)"),
        ("🔥 14 Days — ₹70", "14 Days (₹70)"),
        ("👑 30 Days (1 Month) — ₹150", "30 Days (₹150)"),
    ]
    buttons = []
    for btn_label, plan_text in plans:
        msg = (
            f"Hello Admin, mujhe {plan_text} ka AdsBot Subscription lena hai.\n"
            f"Mera User ID: {user_id}"
        )
        prefill = quote(msg)
        buttons.append([
            InlineKeyboardButton(
                btn_label,
                url=f"https://t.me/{ADMIN_USERNAME}?text={prefill}",
            )
        ])

    buttons.append(
        [InlineKeyboardButton("🔙 Back", callback_data="back_non_sub")]
    )
    return InlineKeyboardMarkup(buttons)


def get_dashboard_keyboard(user_id: int, is_running: bool):
    toggle_text = "🔴 Stop Ads ⏹️" if is_running else "🟢 Start Ads ▶️"
    toggle_data = "stop_ads" if is_running else "start_ads"

    buttons = [
        [
            InlineKeyboardButton(
                "📱 Manage Accounts (Up to 10)",
                callback_data="manage_account",
            )
        ],
        [
            InlineKeyboardButton(
                "🔑 Generate Session String",
                callback_data="gen_session_btn",
            )
        ],
        [
            InlineKeyboardButton("📝 Manage Ads", callback_data="manage_ads"),
            InlineKeyboardButton(
                "⏱️ Interval & Delays",
                callback_data="interval_delays",
            ),
        ],
        [InlineKeyboardButton(toggle_text, callback_data=toggle_data)],
    ]

    if user_id == ADMIN_ID:
        buttons.append([
            InlineKeyboardButton(
                "👑 Open Admin Dashboard",
                callback_data="admin_panel",
            )
        ])
    else:
        buttons.append([
            InlineKeyboardButton(
                "About bot ↗️",
                url=f"https://t.me/{ADMIN_USERNAME}",
            ),
            InlineKeyboardButton(
                "Powered by ↗️",
                url=f"https://t.me/{ADMIN_USERNAME}",
            ),
        ])

    return InlineKeyboardMarkup(buttons)


def get_timing_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "🔄 Set Cycle Interval (Min)",
                callback_data="set_interval_btn",
            )
        ],
        [
            InlineKeyboardButton(
                "⏳ Set Message Delay (Sec)",
                callback_data="set_delay_btn",
            )
        ],
        [
            InlineKeyboardButton(
                "🔙 Back to Dashboard",
                callback_data="back_dashboard",
            )
        ],
    ])


def get_admin_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "➕ Add Subscription",
                callback_data="admin_add",
            ),
            InlineKeyboardButton(
                "🗑️ Remove Subscription",
                callback_data="admin_remove",
            ),
        ],
        [
            InlineKeyboardButton(
                "📋 Active Subscribers",
                callback_data="admin_list",
            ),
            InlineKeyboardButton(
                "📢 Broadcast All",
                callback_data="admin_broadcast",
            ),
        ],
        [
            InlineKeyboardButton(
                "🔙 Switch to User Dashboard",
                callback_data="back_dashboard",
            )
        ],
    ])


def get_accounts_keyboard(user_id: int):
    accounts = get_user_accounts(user_id)
    buttons = []

    if len(accounts) < MAX_ACCOUNTS:
        buttons.append([
            InlineKeyboardButton(
                f"➕ Add via Phone OTP ({len(accounts)}/{MAX_ACCOUNTS})",
                callback_data="add_account",
            )
        ])
        buttons.append([
            InlineKeyboardButton(
                "📋 Add via Session String",
                callback_data="add_session_btn",
            )
        ])

    for acc_id, phone, _ in accounts:
        buttons.append([
            InlineKeyboardButton(
                f"🗑️ Remove {phone}",
                callback_data=f"del_acc_{acc_id}",
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            "🔙 Back to Dashboard",
            callback_data="back_dashboard",
        )
    ])
    return InlineKeyboardMarkup(buttons)


def build_dashboard_caption(user_id: int, sub_info: str):
    _, interval_min, delay_sec, is_running = get_user_settings(user_id)
    acc_count = len(get_user_accounts(user_id))
    ad_status = "running 🚀" if is_running else "stopped ⏹️"

    return (
        f"<b>Powered by @{ADMIN_USERNAME}</b>\n\n"
        f"• Subscription: <b>Active ✅</b>\n"
        f"• Validity: <i>{sub_info}</i>\n"
        f"• Hosted Accounts: <i>{acc_count}/{MAX_ACCOUNTS}</i>\n"
        f"• Advertisement status: <i>{ad_status}</i>\n"
        f"• Cycle Interval: <i>{interval_min} minutes</i>\n"
        f"• Message Delay: <i>{delay_sec}s (+1-5s random)</i>\n\n"
        f"<blockquote>Developed and managed by:\n@{ADMIN_USERNAME}</blockquote>"
    )


def build_admin_caption():
    cursor.execute("SELECT COUNT(*) FROM all_users")
    total_users = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM subscriptions")
    active_subs = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM user_accounts")
    total_accs = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM user_settings WHERE is_running = 1")
    running_ads = cursor.fetchone()[0]

    return (
        "👑 <b>ADMIN CONTROL DASHBOARD</b>\n\n"
        f"👥 Total Bot Users: <b>{total_users}</b>\n"
        f"💎 Active Subscribers: <b>{active_subs}</b>\n"
        f"📱 Total Hosted Accounts: <b>{total_accs}</b>\n"
        f"🚀 Active Ads Campaigns: <b>{running_ads}</b>\n\n"
        "Neeche diye gaye buttons se users aur subscriptions manage karein:"
    )


# ================= MULTI-ACCOUNT AUTO-ADS + ANTI-FLOOD =================

async def send_from_single_account(
    session_str: str, ad_text: str, delay_sec: int, stagger_sec: int = 0
):
    if stagger_sec > 0:
        await asyncio.sleep(stagger_sec)

    total_groups = 0
    sent_count = 0
    failed_count = 0

    client = TelegramClient(
        StringSession(session_str),
        API_ID,
        API_HASH,
        proxy=PROXY_CONFIG,
        receive_updates=False,
    )
    active_clients.add(client)
    try:
        await asyncio.wait_for(client.connect(), timeout=20.0)
        if not await client.is_user_authorized():
            return (0, 0, 0)

        async for dialog in client.iter_dialogs():
            if dialog.is_group:
                total_groups += 1
                safe_delay = delay_sec + random.randint(1, 5)
                try:
                    await client.send_message(dialog.id, ad_text)
                    sent_count += 1
                    await asyncio.sleep(safe_delay)
                except FloodWaitError as e:
                    await asyncio.sleep(e.seconds + 5)
                    try:
                        await client.send_message(dialog.id, ad_text)
                        sent_count += 1
                        await asyncio.sleep(safe_delay)
                    except Exception:
                        failed_count += 1
                except Exception:
                    failed_count += 1
    except asyncio.CancelledError:
        raise
    except Exception:
        pass
    finally:
        await safe_disconnect(client)

    return (total_groups, sent_count, failed_count)


async def auto_ads_worker(user_id: int, bot):
    try:
        while True:
            if not get_subscription_info(user_id):
                cursor.execute(
                    "UPDATE user_settings SET is_running = 0 WHERE user_id = ?",
                    (user_id,),
                )
                conn.commit()
                try:
                    await bot.send_message(
                        chat_id=user_id,
                        text=(
                            "🚫 Aapka Subscription expire ho gaya hai, "
                            "isliye Ads stop kar diye gaye hain. "
                            "Renew karne ke liye /start dabayein."
                        ),
                    )
                except Exception:
                    pass
                break

            ad_text, interval_min, delay_sec, is_running = get_user_settings(
                user_id
            )
            if not is_running:
                break

            accounts = get_user_accounts(user_id)
            if not accounts:
                cursor.execute(
                    "UPDATE user_settings SET is_running = 0 WHERE user_id = ?",
                    (user_id,),
                )
                conn.commit()
                break

            tasks = [
                send_from_single_account(sess, ad_text, delay_sec, idx * 2)
                for idx, (_, _, sess) in enumerate(accounts)
            ]
            results = await asyncio.gather(*tasks)

            total_groups = sum(r[0] for r in results)
            sent_count = sum(r[1] for r in results)
            failed_count = sum(r[2] for r in results)

            report_text = (
                "📊 <b>Ads Delivery Report</b>\n\n"
                f"📱 Active Accounts: <b>{len(accounts)}/{MAX_ACCOUNTS}</b>\n"
                f"📢 Total Groups: <b>{total_groups}</b>\n"
                f"✅ Delivered: <b>{sent_count}</b>\n"
                f"❌ Failed: <b>{failed_count}</b>\n"
                f"🛡️ Safe Delay: <i>{delay_sec}s (+1-5s jitter)</i>\n"
                f"⏱️ Next Cycle: <i>{interval_min} minutes baad</i>"
            )
            try:
                await bot.send_message(
                    chat_id=user_id,
                    text=report_text,
                    parse_mode="HTML",
                )
            except Exception:
                pass

            await asyncio.sleep(interval_min * 60)
    except asyncio.CancelledError:
        pass


# ================= COMMANDS =================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    register_user(user.id)
    sub_info = get_subscription_info(user.id)

    if not sub_info:
        caption = (
            "🔒 <b>Premium AdsBot Access</b>\n\n"
            "Ye bot sirf <b>Subscribed Users</b> ke liye hai. "
            "Free access available nahi hai.\n\n"
            f"🆔 Aapka User ID: <code>{user.id}</code>\n"
            "👇 Subscription plans dekhne ke liye neeche click karein:"
        )
        await update.message.reply_photo(
            photo=BANNER_URL,
            caption=caption,
            parse_mode="HTML",
            reply_markup=get_non_sub_keyboard(user.id),
        )
        return

    _, _, _, is_running = get_user_settings(user.id)
    await update.message.reply_photo(
        photo=BANNER_URL,
        caption=build_dashboard_caption(user.id, sub_info),
        parse_mode="HTML",
        reply_markup=get_dashboard_keyboard(user.id, bool(is_running)),
    )


async def gen_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    register_user(user.id)
    if user.id in user_states and user_states[user.id].get("client"):
        await safe_disconnect(user_states[user.id]["client"])
    user_states[user.id] = {"step": "gen_phone"}
    await update.message.reply_text(
        "🔑 <b>Telethon Session String Generator</b>\n\n"
        "Apna Telegram Phone Number country code ke saath bhejein.\n"
        "Example: <code>+919876543210</code>\n\n"
        "<i>(Cancel karne ke liye /cancel bhejein)</i>",
        parse_mode="HTML",
    )


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    await update.message.reply_photo(
        photo=BANNER_URL,
        caption=build_admin_caption(),
        parse_mode="HTML",
        reply_markup=get_admin_keyboard(),
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid in user_states:
        client = user_states[uid].get("client")
        await safe_disconnect(client)
        del user_states[uid]
        await update.message.reply_text("❌ Current action cancel kar diya gaya.")
    else:
        await update.message.reply_text("Abhi koi active process nahi chal raha hai.")


async def activate_sub_for_user(target_id: int, days: int, bot):
    cursor.execute(
        "SELECT expiry_date FROM subscriptions WHERE user_id = ?",
        (target_id,),
    )
    row = cursor.fetchone()
    now = datetime.now()
    if row:
        current_exp = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
        base_time = current_exp if current_exp > now else now
    else:
        base_time = now

    expiry_dt = base_time + timedelta(days=days)
    exp_str = expiry_dt.strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute(
        "INSERT OR REPLACE INTO subscriptions (user_id, expiry_date) VALUES (?, ?)",
        (target_id, exp_str),
    )
    conn.commit()

    try:
        exp_fmt = expiry_dt.strftime("%d %b %Y, %I:%M %p")
        await bot.send_message(
            chat_id=target_id,
            text=(
                f"🎉 <b>Aapka Subscription Activate Ho Gaya Hai!</b>\n\n"
                f"• Duration: <b>{days} days</b>\n"
                f"• Account Limit: <b>{MAX_ACCOUNTS} Telegram Accounts</b>\n"
                f"• Valid Till: <i>{exp_fmt}</i>\n\n"
                "Ab /start dabakar apne accounts add karein!"
            ),
            parse_mode="HTML",
        )
    except Exception:
        pass
    return expiry_dt


async def add_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if len(context.args) != 2:
        await update.message.reply_text(
            "Usage: `/add <user_id> <days>`",
            parse_mode="Markdown",
        )
        return
    try:
        target_id = int(context.args[0])
        days = int(context.args[1])
    except ValueError:
        await update.message.reply_text(
            "❌ User ID aur Days sirf numbers mein hone chahiye."
        )
        return

    expiry_dt = await activate_sub_for_user(target_id, days, context.bot)
    exp_fmt = expiry_dt.strftime("%d %b %Y, %I:%M %p")
    await update.message.reply_text(
        f"✅ User <code>{target_id}</code> ko <b>{days} days</b> "
        f"ka subscription mil gaya.\nValid Till: {exp_fmt}",
        parse_mode="HTML",
    )


# ================= BUTTON HANDLER =================

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id
    data = query.data

    if data == "gen_session_btn":
        if user_id in user_states and user_states[user_id].get("client"):
            await safe_disconnect(user_states[user_id]["client"])
        user_states[user_id] = {"step": "gen_phone"}
        await safe_answer(query)
        await query.message.reply_text(
            "🔑 <b>Telethon Session String Generator</b>\n\n"
            "Apna Telegram Phone Number country code ke saath bhejein.\n"
            "Example: <code>+919876543210</code>\n\n"
            "<i>(Cancel karne ke liye /cancel bhejein)</i>",
            parse_mode="HTML",
        )
        return

    if data == "save_gen_session":
        sub_info = get_subscription_info(user_id)
        if not sub_info:
            await safe_answer(
                query,
                "🚫 Account host karne ke liye Active Subscription zaroori hai!",
                show_alert=True,
            )
            return

        state = user_states.get(user_id)
        if not state or state.get("step") != "gen_done":
            await safe_answer(
                query,
                "❌ Session expire ho gaya hai, /gen se dobara generate karein.",
                show_alert=True,
            )
            return

        accounts = get_user_accounts(user_id)
        if len(accounts) >= MAX_ACCOUNTS:
            await safe_answer(
                query,
                f"❌ Max {MAX_ACCOUNTS} accounts limit poori ho chuki hai!",
                show_alert=True,
            )
            return

        phone_label = state["phone"]
        session_str = state["session_str"]
        cursor.execute(
            "INSERT INTO user_accounts (user_id, phone, session_str) VALUES (?, ?, ?)",
            (user_id, phone_label, session_str),
        )
        conn.commit()
        del user_states[user_id]
        total_now = len(get_user_accounts(user_id))
        await safe_answer(query, "✅ Account save ho gaya!", show_alert=True)
        await query.message.reply_text(
            f"✅ Account <code>{phone_label}</code> hosted accounts mein save ho gaya! "
            f"({total_now}/{MAX_ACCOUNTS})\n/start dabakar dashboard dekhein.",
            parse_mode="HTML",
        )
        return

    if data == "buy_premium":
        await safe_answer(query)
        plans_caption = (
            "💎 <b>PREMIUM SUBSCRIPTION PLANS</b>\n\n"
            "✨ <b>Features Included:</b>\n"
            f"• Up to <b>{MAX_ACCOUNTS} Telegram Accounts</b> Login\n"
            "• Direct Phone OTP + Session String Generator\n"
            "• Anti-Flood Smart Delay & Live Reports\n\n"
            "💰 <b>Pricing Plans:</b>\n"
            "• <b>1 Day</b> — ₹5\n"
            "• <b>7 Days</b> — ₹35\n"
            "• <b>14 Days</b> — ₹70\n"
            "• <b>30 Days (1 Month)</b> — ₹150\n\n"
            f"🆔 Aapka User ID: <code>{user_id}</code>\n"
            "👇 Jis plan ko buy karna hai us button par click karein:"
        )
        await safe_edit_caption(
            query, plans_caption, get_plans_keyboard(user_id)
        )
        return

    if data == "back_non_sub":
        await safe_answer(query)
        caption = (
            "🔒 <b>Premium AdsBot Access</b>\n\n"
            "Ye bot sirf <b>Subscribed Users</b> ke liye hai. "
            "Free access available nahi hai.\n\n"
            f"🆔 Aapka User ID: <code>{user_id}</code>\n"
            "👇 Subscription plans dekhne ke liye neeche click karein:"
        )
        await safe_edit_caption(query, caption, get_non_sub_keyboard(user_id))
        return

    if data.startswith("admin_"):
        if user_id != ADMIN_ID:
            await safe_answer(query, "🚫 Unauthorized!", show_alert=True)
            return

        if data == "admin_panel":
            await safe_answer(query)
            await safe_edit_caption(
                query, build_admin_caption(), get_admin_keyboard()
            )

        elif data == "admin_add":
            user_states[user_id] = {"step": "admin_add_sub"}
            await safe_answer(query)
            await query.message.reply_text(
                "➕ User ko subscription dene ke liye **User ID** aur **Days** "
                "space dekar bhejein.\n"
                "Example: `987654321 30`\n"
                "_(Cancel karne ke liye /cancel bhejein)_",
                parse_mode="Markdown",
            )

        elif data == "admin_remove":
            user_states[user_id] = {"step": "admin_rem_sub"}
            await safe_answer(query)
            await query.message.reply_text(
                "🗑️ Jis user ka subscription hatana hai uska **User ID** bhejein:\n"
                "_(Cancel karne ke liye /cancel bhejein)_",
                parse_mode="Markdown",
            )

        elif data == "admin_list":
            await safe_answer(query)
            cursor.execute("SELECT user_id, expiry_date FROM subscriptions")
            rows = cursor.fetchall()
            if not rows:
                await query.message.reply_text("Abhi koi active subscriber nahi hai.")
                return
            lines = []
            for uid, exp in rows:
                acc_count = len(get_user_accounts(uid))
                lines.append(
                    f"• <code>{uid}</code> | Acc: {acc_count}/{MAX_ACCOUNTS} | Exp: {exp}"
                )
            await query.message.reply_text(
                "📋 <b>Active Subscribers:</b>\n\n" + "\n".join(lines),
                parse_mode="HTML",
            )

        elif data == "admin_broadcast":
            user_states[user_id] = {"step": "admin_broadcast"}
            await safe_answer(query)
            await query.message.reply_text(
                "📢 Wo message likhein jo sabhi bot users ko bhejna hai:\n"
                "_(Cancel karne ke liye /cancel bhejein)_",
                parse_mode="Markdown",
            )
        return

    sub_info = get_subscription_info(user_id)
    if not sub_info:
        await safe_answer(
            query, "🚫 Aapka subscription expire ho gaya hai!", show_alert=True
        )
        return

    if data == "manage_account":
        await safe_answer(query)
        accounts = get_user_accounts(user_id)
        caption = (
            f"📱 <b>Manage Accounts ({len(accounts)}/{MAX_ACCOUNTS})</b>\n\n"
            "Aap apne ek hi subscription mein <b>10 Telegram accounts</b> tak "
            "Phone OTP ya Session String ke zariye add karke ek saath ads chala sakte hain."
        )
        await safe_edit_caption(query, caption, get_accounts_keyboard(user_id))

    elif data == "add_account":
        accounts = get_user_accounts(user_id)
        if len(accounts) >= MAX_ACCOUNTS:
            await safe_answer(
                query,
                f"❌ Max {MAX_ACCOUNTS} accounts limit poori ho chuki hai!",
                show_alert=True,
            )
            return
        if user_id in user_states and user_states[user_id].get("client"):
            await safe_disconnect(user_states[user_id]["client"])
        user_states[user_id] = {"step": "phone"}
        await safe_answer(query)
        await query.message.reply_text(
            "📱 Apna Telegram Phone Number country code ke saath bhejein.\n"
            "Example: `+919876543210`\n\n"
            "_(Cancel karne ke liye /cancel bhejein)_",
            parse_mode="Markdown",
        )

    elif data == "add_session_btn":
        accounts = get_user_accounts(user_id)
        if len(accounts) >= MAX_ACCOUNTS:
            await safe_answer(
                query,
                f"❌ Max {MAX_ACCOUNTS} accounts limit poori ho chuki hai!",
                show_alert=True,
            )
            return
        if user_id in user_states and user_states[user_id].get("client"):
            await safe_disconnect(user_states[user_id]["client"])
        user_states[user_id] = {"step": "paste_session"}
        await safe_answer(query)
        await query.message.reply_text(
            "📋 Apna <b>Telethon StringSession</b> paste karke bhejein:\n\n"
            "<i>(Security ke liye aapka message verify hote hi delete kar diya jayega. "
            "Cancel karne ke liye /cancel bhejein)</i>",
            parse_mode="HTML",
        )

    elif data.startswith("del_acc_"):
        acc_id = int(data.split("_")[2])
        cursor.execute(
            "DELETE FROM user_accounts WHERE id = ? AND user_id = ?",
            (acc_id, user_id),
        )
        conn.commit()
        await safe_answer(query, "🗑️ Account remove ho gaya!", show_alert=True)
        accounts = get_user_accounts(user_id)
        caption = (
            f"📱 <b>Manage Accounts ({len(accounts)}/{MAX_ACCOUNTS})</b>\n\n"
            "Aap apne ek hi subscription mein <b>10 Telegram accounts</b> tak "
            "Phone OTP ya Session String ke zariye add karke ek saath ads chala sakte hain."
        )
        await safe_edit_caption(query, caption, get_accounts_keyboard(user_id))

    elif data == "back_dashboard":
        await safe_answer(query)
        _, _, _, is_running = get_user_settings(user_id)
        await safe_edit_caption(
            query,
            build_dashboard_caption(user_id, sub_info),
            get_dashboard_keyboard(user_id, bool(is_running)),
        )

    elif data == "manage_ads":
        user_states[user_id] = {"step": "set_ad"}
        await safe_answer(query)
        await query.message.reply_text(
            "📝 Apna Ad message bhejein jo sabhi groups mein send hoga:"
        )

    elif data == "interval_delays":
        await safe_answer(query)
        _, interval_min, delay_sec, _ = get_user_settings(user_id)
        timing_caption = (
            "⏱️ <b>ANTI-FLOOD INTERVAL & DELAYS</b>\n\n"
            f"• <b>Cycle Interval:</b> <i>{interval_min} minutes</i> (Min: {MIN_INTERVAL_MIN}m)\n"
            "  <i>(Har full round ke baad agle round ka wait time)</i>\n\n"
            f"• <b>Message Delay:</b> <i>{delay_sec}s + 1-5s random</i> (Min: {MIN_DELAY_SEC}s)\n"
            "  <i>(Har group message ke beech ka safe gap)</i>\n\n"
            "👇 Kya change karna chahte hain select karein:"
        )
        await safe_edit_caption(query, timing_caption, get_timing_keyboard())

    elif data == "set_interval_btn":
        user_states[user_id] = {"step": "set_interval"}
        await safe_answer(query)
        await query.message.reply_text(
            f"🔄 <b>Cycle Interval</b> minutes mein bhejein (Minimum `{MIN_INTERVAL_MIN}`, Best `15` ya `20`):",
            parse_mode="Markdown",
        )

    elif data == "set_delay_btn":
        user_states[user_id] = {"step": "set_delay"}
        await safe_answer(query)
        await query.message.reply_text(
            f"⏳ <b>Message Delay</b> seconds mein bhejein (Minimum `{MIN_DELAY_SEC}`, Best `15` ya `20`):\n"
            "_(FloodWait se bachne ke liye 15+ seconds best rehta hai)_",
            parse_mode="Markdown",
        )

    elif data == "start_ads":
        accounts = get_user_accounts(user_id)
        if not accounts:
            await safe_answer(
                query,
                "❌ Pehle kam se kam 1 account add karein!",
                show_alert=True,
            )
            return

        cursor.execute(
            "UPDATE user_settings SET is_running = 1 WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()
        if user_id in running_tasks:
            running_tasks[user_id].cancel()
        running_tasks[user_id] = asyncio.create_task(
            auto_ads_worker(user_id, context.bot)
        )

        await safe_answer(query, "🚀 Ads safe mode mein start ho gaye!")
        await safe_edit_caption(
            query,
            build_dashboard_caption(user_id, sub_info),
            get_dashboard_keyboard(user_id, True),
        )

    elif data == "stop_ads":
        cursor.execute(
            "UPDATE user_settings SET is_running = 0 WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()
        if user_id in running_tasks:
            running_tasks[user_id].cancel()
            del running_tasks[user_id]

        await safe_answer(query, "⏹️ Ads stop kar diye gaye!")
        await safe_edit_caption(
            query,
            build_dashboard_caption(user_id, sub_info),
            get_dashboard_keyboard(user_id, False),
        )


# ================= TEXT INPUT HANDLER =================

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id not in user_states:
        return

    state = user_states[user_id]
    text = update.message.text.strip()

    # ---------- ADMIN INPUTS ----------
    if user_id == ADMIN_ID:
        if state["step"] == "admin_add_sub":
            parts = text.split()
            if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
                await update.message.reply_text(
                    "❌ Galat format! Aise bhejein: `987654321 30`",
                    parse_mode="Markdown",
                )
                return
            target_id, days = int(parts[0]), int(parts[1])
            expiry_dt = await activate_sub_for_user(target_id, days, context.bot)
            del user_states[user_id]
            exp_fmt = expiry_dt.strftime("%d %b %Y, %I:%M %p")
            await update.message.reply_text(
                f"✅ User <code>{target_id}</code> ko <b>{days} days</b> "
                f"ka subscription mil gaya.\nValid Till: {exp_fmt}",
                parse_mode="HTML",
            )
            return

        elif state["step"] == "admin_rem_sub":
            if not text.isdigit():
                await update.message.reply_text("❌ Valid numeric User ID bhejein.")
                return
            target_id = int(text)
            cursor.execute(
                "DELETE FROM subscriptions WHERE user_id = ?",
                (target_id,),
            )
            cursor.execute(
                "UPDATE user_settings SET is_running = 0 WHERE user_id = ?",
                (target_id,),
            )
            conn.commit()
            if target_id in running_tasks:
                running_tasks[target_id].cancel()
                del running_tasks[target_id]
            del user_states[user_id]
            await update.message.reply_text(
                f"🗑️ User <code>{target_id}</code> ka subscription hata diya gaya.",
                parse_mode="HTML",
            )
            return

        elif state["step"] == "admin_broadcast":
            del user_states[user_id]
            cursor.execute("SELECT user_id FROM all_users")
            users = cursor.fetchall()
            sent, failed = 0, 0
            for (uid,) in users:
                try:
                    await context.bot.send_message(
                        chat_id=uid,
                        text=f"📢 <b>Announcement</b>\n\n{text}",
                        parse_mode="HTML",
                    )
                    sent += 1
                    await asyncio.sleep(0.1)
                except Exception:
                    failed += 1
            await update.message.reply_text(
                f"✅ Broadcast Complete!\nSent: <b>{sent}</b> | Failed: <b>{failed}</b>",
                parse_mode="HTML",
            )
            return

    # ---------- SESSION STRING GENERATOR FLOW ----------
    if state["step"] == "gen_phone":
        client = TelegramClient(
            StringSession(),
            API_ID,
            API_HASH,
            proxy=PROXY_CONFIG,
            device_model="Samsung Galaxy S23",
            system_version="Android 14",
            app_version="11.4.2",
            lang_code="en",
            system_lang_code="en-US",
            receive_updates=False,
        )
        active_clients.add(client)
        try:
            await asyncio.wait_for(client.connect(), timeout=20.0)
            sent = await asyncio.wait_for(
                client.send_code_request(text), timeout=20.0
            )
            delivery_type = type(sent.type).__name__
            state["client"] = client
            state["phone"] = text
            state["step"] = "gen_otp"
            await update.message.reply_text(
                f"📩 OTP bhej diya gaya hai! (Mode: `{delivery_type}`)\n"
                "Apne Telegram App ki official chat check karein aur code **space ke saath** bhejein.\n"
                "Example: `1 2 3 4 5`",
                parse_mode="Markdown",
            )
        except Exception as e:
            await safe_disconnect(client)
            del user_states[user_id]
            await update.message.reply_text(f"❌ Error: {e}")
        return

    elif state["step"] == "gen_otp":
        otp = text.replace(" ", "").replace("-", "")
        client = state["client"]
        try:
            await client.sign_in(state["phone"], otp)
            me = await client.get_me()
            phone_label = (
                f"+{me.phone}" if me and me.phone else state["phone"]
            )
            session_str = client.session.save()
            await safe_disconnect(client)

            user_states[user_id] = {
                "step": "gen_done",
                "phone": phone_label,
                "session_str": session_str,
            }
            kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "💾 Save Account to AdsBot",
                        callback_data="save_gen_session",
                    )
                ]
            ])
            await update.message.reply_text(
                f"✅ <b>Session String Generated!</b>\n"
                f"📱 Account: <code>{phone_label}</code>\n\n"
                f"🔑 <b>Aapka StringSession (Tap to copy):</b>\n"
                f"<code>{session_str}</code>\n\n"
                "⚠️ <i>Is string ko kisi ke saath share na karein. Neeche button dabakar seedha bot mein save kar sakte hain:</i>",
                parse_mode="HTML",
                reply_markup=kb,
            )
        except SessionPasswordNeededError:
            state["step"] = "gen_2fa"
            await update.message.reply_text(
                "🔐 Aapke account par 2FA Password laga hai. Apna password bhejein:"
            )
        except Exception as e:
            await safe_disconnect(client)
            del user_states[user_id]
            await update.message.reply_text(f"❌ Verification failed: {e}")
        return

    elif state["step"] == "gen_2fa":
        client = state["client"]
        try:
            await client.sign_in(password=text)
            me = await client.get_me()
            phone_label = (
                f"+{me.phone}"
                if me and me.phone
                else state.get("phone", "TG_Account")
            )
            session_str = client.session.save()
            await safe_disconnect(client)

            user_states[user_id] = {
                "step": "gen_done",
                "phone": phone_label,
                "session_str": session_str,
            }
            kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "💾 Save Account to AdsBot",
                        callback_data="save_gen_session",
                    )
                ]
            ])
            await update.message.reply_text(
                f"✅ <b>2FA Verified & Session String Generated!</b>\n"
                f"📱 Account: <code>{phone_label}</code>\n\n"
                f"🔑 <b>Aapka StringSession (Tap to copy):</b>\n"
                f"<code>{session_str}</code>\n\n"
                "⚠️ <i>Is string ko kisi ke saath share na karein. Neeche button dabakar seedha bot mein save kar sakte hain:</i>",
                parse_mode="HTML",
                reply_markup=kb,
            )
        except Exception as e:
            await safe_disconnect(client)
            del user_states[user_id]
            await update.message.reply_text(f"❌ Wrong Password: {e}")
        return

    # ---------- SUBSCRIBER ONLY INPUTS ----------
    if not get_subscription_info(user_id):
        del user_states[user_id]
        return

    if state["step"] == "paste_session":
        if len(get_user_accounts(user_id)) >= MAX_ACCOUNTS:
            del user_states[user_id]
            await update.message.reply_text(
                f"❌ Aap max {MAX_ACCOUNTS} accounts hi add kar sakte hain."
            )
            return

        try:
            await update.message.delete()
        except Exception:
            pass

        wait_msg = await update.message.reply_text("⏳ Session String verify ho raha hai...")
        client = TelegramClient(
            StringSession(text),
            API_ID,
            API_HASH,
            proxy=PROXY_CONFIG,
            receive_updates=False,
        )
        active_clients.add(client)
        try:
            await asyncio.wait_for(client.connect(), timeout=20.0)
            if not await client.is_user_authorized():
                await safe_disconnect(client)
                del user_states[user_id]
                await wait_msg.edit_text(
                    "❌ Invalid ya Expired Session String! Dobara check karke bhejein."
                )
                return

            me = await client.get_me()
            label = f"+{me.phone}" if me and me.phone else f"TG_{me.id}"
            await safe_disconnect(client)

            cursor.execute(
                "INSERT INTO user_accounts (user_id, phone, session_str) "
                "VALUES (?, ?, ?)",
                (user_id, label, text),
            )
            conn.commit()
            del user_states[user_id]
            total_now = len(get_user_accounts(user_id))
            await wait_msg.edit_text(
                f"✅ Account <code>{label}</code> add ho gaya! ({total_now}/{MAX_ACCOUNTS})\n"
                "/start dabakar dashboard dekhein.",
                parse_mode="HTML",
            )
        except Exception as e:
            await safe_disconnect(client)
            del user_states[user_id]
            await wait_msg.edit_text(f"❌ Session verify error: {e}")

    elif state["step"] == "phone":
        if len(get_user_accounts(user_id)) >= MAX_ACCOUNTS:
            del user_states[user_id]
            await update.message.reply_text(
                f"❌ Aap max {MAX_ACCOUNTS} accounts hi add kar sakte hain."
            )
            return

        client = TelegramClient(
            StringSession(),
            API_ID,
            API_HASH,
            proxy=PROXY_CONFIG,
            device_model="Samsung Galaxy S23",
            system_version="Android 14",
            app_version="11.4.2",
            lang_code="en",
            system_lang_code="en-US",
            receive_updates=False,
        )
        active_clients.add(client)
        try:
            await asyncio.wait_for(client.connect(), timeout=20.0)
            sent = await asyncio.wait_for(
                client.send_code_request(text), timeout=20.0
            )
            delivery_type = type(sent.type).__name__
            state["client"] = client
            state["phone"] = text
            state["step"] = "otp"
            await update.message.reply_text(
                f"📩 OTP bhej diya gaya hai! (Mode: `{delivery_type}`)\n"
                "Apne Telegram App ki official chat check karein aur code **space ke saath** bhejein.\n"
                "Example: `1 2 3 4 5`",
                parse_mode="Markdown",
            )
        except Exception as e:
            await safe_disconnect(client)
            del user_states[user_id]
            await update.message.reply_text(f"❌ Error: {e}")

    elif state["step"] == "otp":
        otp = text.replace(" ", "").replace("-", "")
        client = state["client"]
        try:
            await client.sign_in(state["phone"], otp)
            session_str = client.session.save()
            await safe_disconnect(client)
            cursor.execute(
                "INSERT INTO user_accounts (user_id, phone, session_str) "
                "VALUES (?, ?, ?)",
                (user_id, state["phone"], session_str),
            )
            conn.commit()
            del user_states[user_id]
            total_now = len(get_user_accounts(user_id))
            await update.message.reply_text(
                f"✅ Account `{state['phone']}` add ho gaya! ({total_now}/{MAX_ACCOUNTS})\n"
                "/start dabakar dashboard dekhein.",
                parse_mode="Markdown",
            )
        except SessionPasswordNeededError:
            state["step"] = "2fa"
            await update.message.reply_text(
                "🔐 Aapke account par 2FA Password laga hai. Apna password bhejein:"
            )
        except Exception as e:
            await safe_disconnect(client)
            del user_states[user_id]
            await update.message.reply_text(f"❌ Login failed: {e}")

    elif state["step"] == "2fa":
        client = state["client"]
        try:
            await client.sign_in(password=text)
            me = await client.get_me()
            label = (
                f"+{me.phone}"
                if me and me.phone
                else state.get("phone", "TG_Account")
            )
            session_str = client.session.save()
            cursor.execute(
                "INSERT INTO user_accounts (user_id, phone, session_str) "
                "VALUES (?, ?, ?)",
                (user_id, label, session_str),
            )
            conn.commit()
            del user_states[user_id]
            total_now = len(get_user_accounts(user_id))
            await update.message.reply_text(
                f"✅ 2FA Verified! Account <code>{label}</code> add ho gaya "
                f"({total_now}/{MAX_ACCOUNTS}). /start dabayein.",
                parse_mode="HTML",
            )
        except Exception as e:
            del user_states[user_id]
            await update.message.reply_text(f"❌ Wrong Password: {e}")
        finally:
            await safe_disconnect(client)

    elif state["step"] == "set_ad":
        cursor.execute(
            "UPDATE user_settings SET ad_text = ? WHERE user_id = ?",
            (text, user_id),
        )
        conn.commit()
        del user_states[user_id]
        await update.message.reply_text(
            "✅ Ad message save ho gaya! /start dabakar Start Ads par click karein."
        )

    elif state["step"] == "set_interval":
        if not text.isdigit() or int(text) < MIN_INTERVAL_MIN:
            await update.message.reply_text(
                f"❌ FloodWait se bachne ke liye kam se kam `{MIN_INTERVAL_MIN}` minutes dalein.",
                parse_mode="Markdown",
            )
            return
        cursor.execute(
            "UPDATE user_settings SET interval_min = ? WHERE user_id = ?",
            (int(text), user_id),
        )
        conn.commit()
        del user_states[user_id]
        await update.message.reply_text(
            f"✅ Cycle Interval **{text} minutes** set ho gaya! /start dabakar dashboard dekhein.",
            parse_mode="Markdown",
        )

    elif state["step"] == "set_delay":
        if not text.isdigit() or int(text) < MIN_DELAY_SEC:
            await update.message.reply_text(
                f"❌ FloodWait se bachne ke liye kam se kam `{MIN_DELAY_SEC}` seconds dalein.",
                parse_mode="Markdown",
            )
            return
        cursor.execute(
            "UPDATE user_settings SET delay_sec = ? WHERE user_id = ?",
            (int(text), user_id),
        )
        conn.commit()
        del user_states[user_id]
        await update.message.reply_text(
            f"✅ Message Delay **{text} seconds (+1-5s random)** set ho gaya! /start dabakar dashboard dekhein.",
            parse_mode="Markdown",
        )


async def post_init(application: Application):
    cursor.execute("SELECT user_id FROM user_settings WHERE is_running = 1")
    for (uid,) in cursor.fetchall():
        if get_subscription_info(uid):
            running_tasks[uid] = asyncio.create_task(
                auto_ads_worker(uid, application.bot)
            )
        else:
            cursor.execute(
                "UPDATE user_settings SET is_running = 0 WHERE user_id = ?",
                (uid,),
            )
    conn.commit()


async def post_shutdown(application: Application):
    tasks_to_wait = list(running_tasks.values())
    for task in tasks_to_wait:
        task.cancel()

    if tasks_to_wait:
        await asyncio.gather(*tasks_to_wait, return_exceptions=True)
    running_tasks.clear()

    for state in list(user_states.values()):
        client = state.get("client")
        if client:
            active_clients.add(client)
    user_states.clear()

    if active_clients:
        await asyncio.gather(
            *(safe_disconnect(c) for c in list(active_clients)),
            return_exceptions=True,
        )
    active_clients.clear()


async def run_bot():
    req = HTTPXRequest(
        connect_timeout=30.0,
        read_timeout=30.0,
        write_timeout=30.0,
        pool_timeout=30.0,
    )
    updates_req = HTTPXRequest(
        connect_timeout=30.0,
        read_timeout=30.0,
        write_timeout=30.0,
        pool_timeout=30.0,
    )

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .request(req)
        .get_updates_request(updates_req)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("gen", gen_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("add", add_subscription))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(global_error_handler)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await app.initialize()
    await app.start()
    await app.updater.start_polling(
        bootstrap_retries=-1, drop_pending_updates=True
    )

    print("AdsBot (Session Generator + Proxy + Multi-Account) chal raha hai...")

    try:
        await stop_event.wait()
    except asyncio.CancelledError:
        pass
    finally:
        if app.updater.running:
            await app.updater.stop()
        if app.running:
            await app.stop()
        await app.shutdown()


def main():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    main_task = loop.create_task(run_bot())
    try:
        loop.run_until_complete(main_task)
    except KeyboardInterrupt:
        main_task.cancel()
        try:
            loop.run_until_complete(main_task)
        except (asyncio.CancelledError, KeyboardInterrupt):
            pass
    finally:
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(
                asyncio.gather(*pending, return_exceptions=True)
            )
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        loop.close()
        print("AdsBot safely band ho gaya.")


if __name__ == "__main__":
    main()