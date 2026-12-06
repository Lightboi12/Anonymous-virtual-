import asyncio
import os
import random
import re
import sqlite3
import time

from aiohttp import web
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.types import (
    ChatMemberUpdated, Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, BotCommand,
    BotCommandScopeDefault, BotCommandScopeChat,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
DB_PATH = os.getenv("DB_PATH", "bot.db")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "change-this-secret")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
PORT = int(os.getenv("PORT", "10000"))
# Optional seeds so settings survive Render restarts (the free-tier disk is wiped):
#   OWNER_IDS=111,222
#   FORCE_JOIN=@mychannel,-1001234567890|https://t.me/+inviteLink
OWNER_IDS = [int(x) for x in os.getenv("OWNER_IDS", "").replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()]
FORCE_JOIN = [x.strip() for x in os.getenv("FORCE_JOIN", "").split(",") if x.strip()]

if not TOKEN or not ADMIN_ID:
    raise RuntimeError("Set BOT_TOKEN and ADMIN_ID environment variables.")

bot = Bot(TOKEN)
dp = Dispatcher()
support_waiting = {}  # user_id -> ticket kind ("support" or "bug")

MAIN_KB = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🎯 Get Signal")],
        [KeyboardButton(text="📜 History"), KeyboardButton(text="📊 My Stats")],
        [KeyboardButton(text="🏆 Leaderboard"), KeyboardButton(text="⚙️ Risk Level")],
        [KeyboardButton(text="🆘 Support")],
    ],
    resize_keyboard=True,
)

RISK = {
    "safe":     {"label": "🟢 Safe",     "target": (1.20, 1.80), "conf": (78, 95)},
    "balanced": {"label": "🟡 Balanced", "target": (1.50, 3.00), "conf": (62, 88)},
    "risky":    {"label": "🔴 Risky",    "target": (2.50, 6.00), "conf": (45, 75)},
}

FAQ_TEXT = (
    "❓ FAQ\n\n"
    "• How do signals work?\n"
    "Tap 🎯 Get Signal for a cash-out target and a confidence score.\n\n"
    "• What is Reveal Result?\n"
    "It shows how the round ended so the signal can be marked WIN or LOSS.\n\n"
    "• What does Risk Level change?\n"
    "Safe gives lower targets, Risky gives higher ones.\n\n"
    "• Why did my history reset?\n"
    "The server can restart and clear stored data.\n\n"
    "• Need more help?\n"
    "Open Support and tap 💬 Contact Support."
)

# Button colours (Bot API 9.4): "primary" = blue, "success" = green, "danger" = red
def ibtn(text, data, style=None):
    kwargs = {"text": text, "callback_data": data}
    if style:
        kwargs["style"] = style
    return InlineKeyboardButton(**kwargs)


RISK_STYLE = {"safe": "success", "balanced": "primary", "risky": "danger"}


def risk_kb(current):
    return InlineKeyboardMarkup(inline_keyboard=[[
        ibtn(("✔ " if key == current else "") + cfg["label"], f"risk:{key}", RISK_STYLE[key])
        for key, cfg in RISK.items()
    ]])

# ---------------------------------------------------------------- database

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with db() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                created_at INTEGER,
                risk TEXT NOT NULL DEFAULT 'balanced'
            );
            CREATE TABLE IF NOT EXISTS signals(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                target REAL NOT NULL,
                confidence INTEGER NOT NULL,
                result REAL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS owners(
                user_id INTEGER PRIMARY KEY,
                added_by INTEGER,
                created_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS targets(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                chat_id TEXT NOT NULL UNIQUE,
                url TEXT NOT NULL,
                label TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tickets(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                message TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                reply TEXT,
                created_at INTEGER NOT NULL
            );
            """
        )
        try:  # upgrade databases created by the previous version
            con.execute("ALTER TABLE users ADD COLUMN risk TEXT NOT NULL DEFAULT 'balanced'")
        except sqlite3.OperationalError:
            pass


def save_user(u):
    with db() as con:
        con.execute(
            "INSERT INTO users(user_id,username,first_name,created_at) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name",
            (u.id, u.username, u.first_name, int(time.time())),
        )


def get_risk(uid):
    with db() as con:
        row = con.execute("SELECT risk FROM users WHERE user_id=?", (uid,)).fetchone()
    return row["risk"] if row and row["risk"] in RISK else "balanced"


def is_primary(uid):
    return uid == ADMIN_ID


def is_owner(uid):
    if is_primary(uid):
        return True
    with db() as con:
        return con.execute("SELECT 1 FROM owners WHERE user_id=?", (uid,)).fetchone() is not None


def staff_ids():
    with db() as con:
        ids = {r["user_id"] for r in con.execute("SELECT user_id FROM owners")}
    ids.add(ADMIN_ID)
    return ids


def display_name(row_or_user):
    username = row_or_user["username"] if isinstance(row_or_user, sqlite3.Row) else row_or_user.username
    first = row_or_user["first_name"] if isinstance(row_or_user, sqlite3.Row) else row_or_user.first_name
    return f"@{username}" if username else (first or "User")

# ------------------------------------------------------- force join gate

JOIN_TEXT = (
    "🔐 JOIN OUR REQUIRED CHANNELS TO USE THIS BOT\n\n"
    "Join every channel/group below, then tap ✅ I've Joined."
)
BOT = {"username": ""}
bg_tasks = set()
INVITE_RE = re.compile(r"(?:t\.me|telegram\.me)/(?:\+|joinchat/)", re.I)
PUBLIC_RE = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,})", re.I)
joined_cache = {}  # user_id -> time until which a successful check is trusted
CACHE_SECONDS = 60


def targets():
    with db() as con:
        return [dict(r) for r in con.execute("SELECT * FROM targets ORDER BY id")]


def get_setting(key, default=""):
    with db() as con:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    with db() as con:
        con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))


def ubtn(text, url, style=None):
    kwargs = {"text": text, "url": url}
    if style:
        kwargs["style"] = style
    return InlineKeyboardButton(**kwargs)


def join_kb(missing):
    rows = [[InlineKeyboardButton(text=f"📢 Join {t['label']}", url=t["url"], style="primary")] for t in missing]
    rows.append([ibtn("✅ I've Joined", "verify_join", "success")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def missing_targets(uid):
    """Required chats the user has NOT joined. Chats the bot cannot check are skipped."""
    missing = []
    for t in targets():
        try:
            member = await bot.get_chat_member(t["chat_id"], uid)
            if member.status in ("left", "kicked"):
                missing.append(t)
            elif member.status == "restricted" and getattr(member, "is_member", True) is False:
                missing.append(t)
        except TelegramBadRequest as e:
            if "user not found" in str(e).lower() or "participant_id_invalid" in str(e).lower():
                missing.append(t)
            else:
                print(f"[force-join] cannot check {t['chat_id']}: {e}")
        except Exception as e:
            print(f"[force-join] cannot check {t['chat_id']}: {e}")
    return missing


class JoinGate(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = event.from_user
        is_cb = isinstance(event, CallbackQuery)
        chat_type = event.message.chat.type if is_cb and event.message else getattr(getattr(event, "chat", None), "type", "private")
        if (
            not user or user.is_bot or chat_type != "private"
            or is_owner(user.id)
            or (is_cb and event.data == "verify_join")
            or joined_cache.get(user.id, 0) > time.time()
            or not targets()
        ):
            return await handler(event, data)
        missing = await missing_targets(user.id)
        if not missing:
            joined_cache[user.id] = time.time() + CACHE_SECONDS
            return await handler(event, data)
        joined_cache.pop(user.id, None)
        support_waiting.pop(user.id, None)
        if is_cb:
            await event.answer("Join the required channels first.", show_alert=True)
            return await event.message.answer(JOIN_TEXT, reply_markup=join_kb(missing))
        await event.answer(JOIN_TEXT, reply_markup=join_kb(missing))


dp.message.outer_middleware(JoinGate())
dp.callback_query.outer_middleware(JoinGate())


async def resolve_target(ref, invite=None, want=None):
    ref = ref.strip()
    if INVITE_RE.search(ref):  # private invite link given first: chat id must follow
        raise ValueError("For private chats send: /addforce%s <chat_id> <invite_link>" % (want or "channel"))
    m = PUBLIC_RE.search(ref)
    if m:
        ref = "@" + m.group(1)
    if ref.lstrip("-").isdigit():
        chat_ref = int(ref)
    else:
        chat_ref = ref if ref.startswith("@") else "@" + ref
    try:
        chat = await bot.get_chat(chat_ref)
    except Exception:
        raise ValueError("I can't find that chat. Check the @username or ID.")
    kind = "channel" if chat.type == "channel" else "group"
    if chat.type not in ("channel", "group", "supergroup"):
        raise ValueError("That is not a channel or group.")
    if want and kind != want:
        raise ValueError(f"That chat is a {kind}. Use /addforce{kind} instead.")
    try:
        me = await bot.get_chat_member(chat.id, bot.id)
    except Exception:
        raise ValueError("Add this bot to that chat as an admin first, then try again.")
    if me.status not in ("administrator", "creator"):
        raise ValueError("Make this bot an admin in that chat first, then try again.")
    url = invite or (f"https://t.me/{chat.username}" if chat.username else None)
    if not url:
        try:
            url = await bot.export_chat_invite_link(chat.id)
        except Exception:
            raise ValueError("That chat is private. Add an invite link: /addforce%s <id> <invite_link>" % kind)
    return {"kind": kind, "chat_id": str(chat.id), "url": url, "label": chat.title or str(ref)}


def save_target(t):
    with db() as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO targets(kind,chat_id,url,label) VALUES(?,?,?,?)",
            (t["kind"], t["chat_id"], t["url"], t["label"]),
        )
        return cur.rowcount > 0


# ------------------------------------------------------------ signal logic

def random_multiplier():
    """Crash-style multiplier: many low values, occasional high ones."""
    return round(min(max(1.0, 0.97 / (1 - random.random())), 200.0), 2)


def make_signal(risk):
    cfg = RISK[risk]
    target = round(random.uniform(*cfg["target"]), 2)
    confidence = random.randint(*cfg["conf"])
    return target, confidence


def signal_text(sig_id, target, confidence, risk):
    return (
        f"🧪 Crash Signal #{sig_id} · simulated\n\n"
        f"✈️ Cash out at: {target}x\n"
        f"📈 Confidence: {confidence}%\n"
        f"🎚 Mode: {RISK[risk]['label']}\n"
        f"⏱ Enter the next round"
    )


def reveal_kb(sig_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [ibtn("🔎 Reveal Result", f"reveal:{sig_id}", "primary")],
        [ibtn("🆘 Support", "sup:menu", "danger")],
    ])


def after_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [ibtn("🎯 New Signal", "newsignal", "success")],
        [ibtn("🆘 Support", "sup:menu", "danger")],
    ])


def support_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [ibtn("💬 Contact Support", "sup:contact", "success")],
        [ibtn("🐞 Report a Problem", "sup:bug", "danger")],
        [ibtn("❓ FAQ", "sup:faq", "primary"),
         ibtn("🎫 My Tickets", "sup:tickets", "primary")],
    ])


async def send_signal(user, target_message: Message):
    save_user(user)
    risk = get_risk(user.id)
    target, confidence = make_signal(risk)
    with db() as con:
        cur = con.execute(
            "INSERT INTO signals(user_id,target,confidence,created_at) VALUES(?,?,?,?)",
            (user.id, target, confidence, int(time.time())),
        )
        sig_id = cur.lastrowid
    await target_message.answer(signal_text(sig_id, target, confidence, risk), reply_markup=reveal_kb(sig_id))

# ---------------------------------------------------------- user handlers

@dp.message(CommandStart())
async def start(message: Message):
    save_user(message.from_user)
    support_waiting.pop(message.from_user.id, None)
    await message.answer(
        "✈️ Aviator Signals\n\nTap 🎯 Get Signal to receive the next round's signal.",
        reply_markup=MAIN_KB,
    )


@dp.message(Command("help"))
async def help_cmd(message: Message):
    text = (
        "🎯 /signal — get a new signal\n"
        "📜 /history — your last 10 signals\n"
        "📊 /mystats — your hit rate and streaks\n"
        "🏆 /leaderboard — top players\n"
        "⚙️ /risk — change risk level\n"
        "🆘 /support — help and tickets\n"
        "🆔 /id — show your Telegram ID"
    )
    if is_owner(message.from_user.id):
        text += (
            "\n\n🛠 Staff\n"
            "/stats · /broadcast · /listowner · /tickets · /reply · /close\n"
            "/addforcechannel · /addforcegroup · /listforce\n"
            "/delchannel · /delgroup · /postsignal · /autopost"
        )
        if is_primary(message.from_user.id):
            text += "\n/addowner · /delowner"
    await message.answer(text, reply_markup=MAIN_KB)


@dp.message(Command("id"))
async def id_cmd(message: Message):
    if message.reply_to_message and message.reply_to_message.from_user and is_owner(message.from_user.id):
        u = message.reply_to_message.from_user
        return await message.answer(f"🆔 {display_name(u)}: {u.id}")
    await message.answer(f"🆔 Your Telegram ID: {message.from_user.id}")


@dp.message(Command("signal"))
@dp.message(F.text == "🎯 Get Signal")
async def get_signal(message: Message):
    await send_signal(message.from_user, message)


@dp.callback_query(F.data == "newsignal")
async def new_signal_cb(callback: CallbackQuery):
    await callback.answer()
    await send_signal(callback.from_user, callback.message)


@dp.callback_query(F.data.startswith("reveal:"))
async def reveal(callback: CallbackQuery):
    sig_id = int(callback.data.split(":")[1])
    with db() as con:
        row = con.execute(
            "SELECT * FROM signals WHERE id=? AND user_id=?", (sig_id, callback.from_user.id)
        ).fetchone()
        if not row:
            return await callback.answer("Signal not found.", show_alert=True)
        result = row["result"]
        if result is None:
            result = random_multiplier()
            con.execute("UPDATE signals SET result=? WHERE id=?", (result, sig_id))
    won = result >= row["target"]
    await callback.answer()
    await callback.message.edit_text(
        signal_text(sig_id, row["target"], row["confidence"], get_risk(callback.from_user.id))
        + f"\n\n🏁 Round crashed at {result}x\n{'✅ WIN' if won else '❌ LOSS'}",
        reply_markup=after_kb(),
    )


@dp.message(Command("history"))
@dp.message(F.text == "📜 History")
async def history(message: Message):
    with db() as con:
        rows = con.execute(
            "SELECT * FROM signals WHERE user_id=? ORDER BY id DESC LIMIT 10",
            (message.from_user.id,),
        ).fetchall()
    if not rows:
        return await message.answer("No signals yet. Tap 🎯 Get Signal.", reply_markup=MAIN_KB)
    lines = []
    for r in rows:
        if r["result"] is None:
            tag = "⏳ pending"
        else:
            tag = f"{'✅' if r['result'] >= r['target'] else '❌'} crashed {r['result']}x"
        lines.append(f"#{r['id']} · {r['target']}x · {tag}")
    await message.answer("📜 Last signals\n\n" + "\n".join(lines), reply_markup=MAIN_KB)


@dp.message(Command("mystats"))
@dp.message(F.text == "📊 My Stats")
async def my_stats(message: Message):
    with db() as con:
        rows = con.execute(
            "SELECT target, result FROM signals WHERE user_id=? AND result IS NOT NULL ORDER BY id",
            (message.from_user.id,),
        ).fetchall()
    if not rows:
        return await message.answer("No finished signals yet.", reply_markup=MAIN_KB)
    outcomes = [r["result"] >= r["target"] for r in rows]
    wins = sum(outcomes)
    best = cur = 0
    for o in outcomes:
        cur = cur + 1 if o else 0
        best = max(best, cur)
    current = 0
    for o in reversed(outcomes):
        if not o:
            break
        current += 1
    await message.answer(
        f"📊 Your stats\n\n"
        f"Signals: {len(outcomes)}\nWins: {wins}\nLosses: {len(outcomes) - wins}\n"
        f"Hit rate: {wins / len(outcomes):.0%}\n"
        f"🔥 Current streak: {current}\n🏅 Best streak: {best}\n"
        f"🎚 Risk level: {RISK[get_risk(message.from_user.id)]['label']}",
        reply_markup=MAIN_KB,
    )


@dp.message(Command("leaderboard"))
@dp.message(F.text == "🏆 Leaderboard")
async def leaderboard(message: Message):
    with db() as con:
        rows = con.execute(
            """
            SELECT u.username, u.first_name, COUNT(*) n,
                   SUM(CASE WHEN s.result >= s.target THEN 1 ELSE 0 END) w
            FROM signals s JOIN users u ON u.user_id = s.user_id
            WHERE s.result IS NOT NULL
            GROUP BY s.user_id HAVING n >= 5
            ORDER BY (w * 1.0 / n) DESC, n DESC LIMIT 10
            """
        ).fetchall()
    if not rows:
        return await message.answer(
            "🏆 No ranking yet. Finish at least 5 signals to appear here.", reply_markup=MAIN_KB
        )
    medals = ["🥇", "🥈", "🥉"]
    lines = [
        f"{medals[i] if i < 3 else str(i + 1) + '.'} {display_name(r)} — {r['w'] / r['n']:.0%} ({r['n']} signals)"
        for i, r in enumerate(rows)
    ]
    await message.answer("🏆 Top players\n\n" + "\n".join(lines), reply_markup=MAIN_KB)


@dp.message(Command("risk"))
@dp.message(F.text == "⚙️ Risk Level")
async def risk_menu(message: Message):
    kb = risk_kb(get_risk(message.from_user.id))
    await message.answer(
        "⚙️ Choose your risk level\n\n"
        "🟢 Safe — lower targets\n🟡 Balanced — medium targets\n🔴 Risky — high targets",
        reply_markup=kb,
    )


@dp.callback_query(F.data.startswith("risk:"))
async def risk_set(callback: CallbackQuery):
    key = callback.data.split(":")[1]
    if key not in RISK:
        return await callback.answer()
    save_user(callback.from_user)
    with db() as con:
        con.execute("UPDATE users SET risk=? WHERE user_id=?", (key, callback.from_user.id))
    await callback.answer(f"Risk level: {RISK[key]['label']}")
    await callback.message.edit_reply_markup(reply_markup=risk_kb(key))

# ------------------------------------------------------------ support flow

@dp.message(Command("support"))
@dp.message(F.text == "🆘 Support")
async def support_menu(message: Message):
    await message.answer("🆘 Support Center\n\nHow can we help?", reply_markup=support_kb())


@dp.callback_query(F.data == "sup:menu")
async def sup_menu_cb(callback: CallbackQuery):
    await callback.answer()
    await callback.message.answer("🆘 Support Center\n\nHow can we help?", reply_markup=support_kb())


@dp.callback_query(F.data.in_({"sup:contact", "sup:bug"}))
async def sup_begin(callback: CallbackQuery):
    kind = "bug" if callback.data == "sup:bug" else "support"
    support_waiting[callback.from_user.id] = kind
    await callback.answer()
    prompt = "🐞 Describe the problem you found." if kind == "bug" else "💬 Type your message for support."
    await callback.message.answer(prompt + "\n\nSend /cancel to stop.")


@dp.callback_query(F.data == "sup:faq")
async def sup_faq(callback: CallbackQuery):
    await callback.answer()
    await callback.message.answer(FAQ_TEXT)


@dp.callback_query(F.data == "sup:tickets")
async def sup_tickets(callback: CallbackQuery):
    await callback.answer()
    with db() as con:
        rows = con.execute(
            "SELECT * FROM tickets WHERE user_id=? ORDER BY id DESC LIMIT 5", (callback.from_user.id,)
        ).fetchall()
    if not rows:
        return await callback.message.answer("🎫 You have no tickets yet.")
    icons = {"open": "🟡 Open", "answered": "🟢 Answered", "closed": "⚪ Closed"}
    parts = []
    for r in rows:
        block = f"#{r['id']} · {icons.get(r['status'], r['status'])}\n{r['message'][:120]}"
        if r["reply"]:
            block += f"\n↪ Reply: {r['reply'][:200]}"
        parts.append(block)
    await callback.message.answer("🎫 Your tickets\n\n" + "\n\n".join(parts))


@dp.message(Command("cancel"))
async def cancel(message: Message):
    if support_waiting.pop(message.from_user.id, None):
        await message.answer("Cancelled.", reply_markup=MAIN_KB)
    else:
        await message.answer("Nothing to cancel.", reply_markup=MAIN_KB)

# ------------------------------------------------------------ staff tools

def staff_only(message: Message):
    return is_owner(message.from_user.id)


@dp.message(Command("stats"))
async def admin_stats(message: Message):
    if not staff_only(message):
        return
    day_ago = int(time.time()) - 86400
    with db() as con:
        users = con.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        new24 = con.execute("SELECT COUNT(*) n FROM users WHERE created_at>?", (day_ago,)).fetchone()["n"]
        total = con.execute("SELECT COUNT(*) n FROM signals").fetchone()["n"]
        done = con.execute("SELECT COUNT(*) n FROM signals WHERE result IS NOT NULL").fetchone()["n"]
        wins = con.execute(
            "SELECT COUNT(*) n FROM signals WHERE result IS NOT NULL AND result>=target"
        ).fetchone()["n"]
        sig24 = con.execute("SELECT COUNT(*) n FROM signals WHERE created_at>?", (day_ago,)).fetchone()["n"]
        open_t = con.execute("SELECT COUNT(*) n FROM tickets WHERE status='open'").fetchone()["n"]
        owners = con.execute("SELECT COUNT(*) n FROM owners").fetchone()["n"]
    rate = f"{wins / done:.0%}" if done else "—"
    await message.answer(
        "📊 Bot statistics\n\n"
        f"👥 Users: {users} (+{new24} in 24h)\n"
        f"🎯 Signals: {total} (+{sig24} in 24h)\n"
        f"🏁 Revealed: {done}\n"
        f"✅ Global hit rate: {rate}\n"
        f"🎫 Open tickets: {open_t}\n"
        f"🛡 Owners: {owners}"
    )


@dp.message(Command("broadcast"))
async def broadcast(message: Message, command: CommandObject):
    if not staff_only(message):
        return
    reply = message.reply_to_message
    text = (command.args or "").strip()
    if not reply and not text:
        return await message.answer(
            "Usage:\n/broadcast your message\nor reply to any message with /broadcast"
        )
    with db() as con:
        ids = [r["user_id"] for r in con.execute("SELECT user_id FROM users")]
    tlist = targets()
    status = await message.answer(f"📣 Sending to {len(ids)} users and {len(tlist)} channels/groups…")

    async def deliver(chat_id):
        if reply:
            await bot.copy_message(chat_id, reply.chat.id, reply.message_id)
        else:
            await bot.send_message(chat_id, f"📢 {text}")

    sent = failed = t_sent = t_failed = 0
    for uid in ids:
        try:
            await deliver(uid)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)
    for t in tlist:
        try:
            await deliver(int(t["chat_id"]))
            t_sent += 1
        except Exception:
            t_failed += 1
        await asyncio.sleep(0.05)
    await status.edit_text(
        "📣 Broadcast finished\n"
        f"👤 Users — ✅ {sent} · ❌ {failed}\n"
        f"📢 Channels/groups — ✅ {t_sent} · ❌ {t_failed}"
    )


@dp.message(Command("addowner"))
async def add_owner(message: Message, command: CommandObject):
    if not is_primary(message.from_user.id):
        return
    arg = (command.args or "").strip()
    if not arg.isdigit() and message.reply_to_message and message.reply_to_message.from_user:
        arg = str(message.reply_to_message.from_user.id)
    if not arg.isdigit():
        return await message.answer("Usage: /addowner <user_id> (or reply to the user's message)")
    uid = int(arg)
    if uid == ADMIN_ID:
        return await message.answer("That's already the primary admin.")
    with db() as con:
        con.execute(
            "INSERT OR REPLACE INTO owners(user_id,added_by,created_at) VALUES(?,?,?)",
            (uid, message.from_user.id, int(time.time())),
        )
    await message.answer(f"✅ {uid} is now an owner.")
    try:
        await bot.send_message(uid, "🛡 You were added as an owner. Send /help to see staff commands.")
    except Exception:
        pass


@dp.message(Command("delowner"))
async def del_owner(message: Message, command: CommandObject):
    if not is_primary(message.from_user.id):
        return
    arg = (command.args or "").strip()
    if not arg.isdigit() and message.reply_to_message and message.reply_to_message.from_user:
        arg = str(message.reply_to_message.from_user.id)
    if not arg.isdigit():
        return await message.answer("Usage: /delowner <user_id>")
    with db() as con:
        cur = con.execute("DELETE FROM owners WHERE user_id=?", (int(arg),))
    await message.answer("✅ Owner removed." if cur.rowcount else "That user is not an owner.")


@dp.message(Command("listowner"))
async def list_owner(message: Message):
    if not staff_only(message):
        return
    with db() as con:
        rows = con.execute(
            "SELECT o.user_id, u.username, u.first_name FROM owners o LEFT JOIN users u ON u.user_id=o.user_id"
        ).fetchall()
    lines = [f"👑 Primary admin: {ADMIN_ID}"]
    for r in rows:
        name = f"@{r['username']}" if r["username"] else (r["first_name"] or "")
        lines.append(f"🛡 {r['user_id']} {name}".rstrip())
    await message.answer("\n".join(lines))


@dp.callback_query(F.data == "verify_join")
async def verify_join(callback: CallbackQuery):
    missing = await missing_targets(callback.from_user.id)
    if missing:
        names = ", ".join(t["label"] for t in missing)
        await callback.answer(f"Not joined yet: {names}", show_alert=True)
        try:
            await callback.message.edit_reply_markup(reply_markup=join_kb(missing))
        except Exception:
            pass
        return
    joined_cache[callback.from_user.id] = time.time() + CACHE_SECONDS
    save_user(callback.from_user)
    await callback.answer("Membership verified!")
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.message.answer(
        "✅ Membership verified!\n\n✈️ Aviator Signals\nTap 🎯 Get Signal to receive the next round's signal.",
        reply_markup=MAIN_KB,
    )


async def add_force(message: Message, command: CommandObject, want):
    if not staff_only(message):
        return
    parts = (command.args or "").split()
    if not parts:
        return await message.answer(
            f"Usage:\n/addforce{want} @username\n/addforce{want} <chat_id> <invite_link>\n\n"
            "The bot must be an admin in that chat."
        )
    invite = parts[1] if len(parts) > 1 and parts[1].startswith("http") else None
    if INVITE_RE.search(parts[0]) and len(parts) > 1 and parts[1].lstrip("-").isdigit():
        parts[0], invite = parts[1], parts[0]
    try:
        t = await resolve_target(parts[0], invite, want)
    except ValueError as e:
        return await message.answer(f"⚠️ {e}")
    added = save_target(t)
    await message.answer(f"✅ Required {t['kind']} added: {t['label']}" if added else "That chat is already required.")


@dp.message(Command("addforcechannel"))
async def add_force_channel(message: Message, command: CommandObject):
    await add_force(message, command, "channel")


@dp.message(Command("addforcegroup"))
async def add_force_group(message: Message, command: CommandObject):
    await add_force(message, command, "group")


@dp.message(Command("listforce"))
async def list_force(message: Message):
    if not staff_only(message):
        return
    rows = targets()
    if not rows:
        return await message.answer("No required channels or groups yet.")
    lines = [f"{t['id']}. {'📢' if t['kind'] == 'channel' else '👥'} {t['label']}\n   {t['chat_id']} · {t['url']}" for t in rows]
    await message.answer("🔐 Required to use the bot\n\n" + "\n".join(lines) + "\n\nRemove with /delchannel or /delgroup <link>")


@dp.message(Command("removeforce"))
async def remove_force(message: Message, command: CommandObject):
    if not staff_only(message):
        return
    ref = (command.args or "").strip()
    if not ref:
        return await message.answer("Usage: /removeforce <number | chat_id | @username | link>")
    with db() as con:
        cur = con.execute(
            "DELETE FROM targets WHERE CAST(id AS TEXT)=? OR chat_id=? OR url=? OR LOWER(url)=LOWER(?)",
            (ref, ref, ref, "https://t.me/" + ref.lstrip("@")),
        )
    joined_cache.clear()
    await message.answer("✅ Removed." if cur.rowcount else "No required chat matches that.")


async def remove_kind(message: Message, command: CommandObject, kind: str):
    if not staff_only(message):
        return
    ref = (command.args or "").strip().split()
    cmd = "delchannel" if kind == "channel" else "delgroup"
    if not ref:
        return await message.answer(f"Usage: /{cmd} <link | @username | chat_id>")
    ref = ref[0]
    low = ref.lower().rstrip("/")
    m = None if INVITE_RE.search(ref) else PUBLIC_RE.search(ref)
    name = m.group(1).lower() if m else (low[1:] if low.startswith("@") else None)
    with db() as con:
        rows = con.execute("SELECT * FROM targets WHERE kind=?", (kind,)).fetchall()
        ids = [
            r["id"] for r in rows
            if ref == r["chat_id"] or low == (r["url"] or "").lower().rstrip("/")
            or (name and (r["url"] or "").lower().rstrip("/").endswith("/" + name))
        ]
        for i in ids:
            con.execute("DELETE FROM targets WHERE id=?", (i,))
    joined_cache.clear()
    await message.answer(
        f"✅ {kind.capitalize()} removed." if ids else f"No {kind} matches that. Check /listforce."
    )


@dp.message(Command("delchannel"))
async def del_channel(message: Message, command: CommandObject):
    await remove_kind(message, command, "channel")


@dp.message(Command("delgroup"))
async def del_group(message: Message, command: CommandObject):
    await remove_kind(message, command, "group")


@dp.message(Command("tickets"))
async def list_tickets(message: Message):
    if not staff_only(message):
        return
    with db() as con:
        rows = con.execute(
            "SELECT * FROM tickets WHERE status='open' ORDER BY id DESC LIMIT 10"
        ).fetchall()
    if not rows:
        return await message.answer("🎫 No open tickets.")
    lines = [f"#{r['id']} · user {r['user_id']} · {r['kind']}\n{r['message'][:100]}" for r in rows]
    await message.answer("🎫 Open tickets\n\n" + "\n\n".join(lines) + "\n\nUse /reply <id> <text> or /close <id>")


@dp.message(Command("reply"))
async def reply_ticket(message: Message, command: CommandObject):
    if not staff_only(message):
        return
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[0].isdigit():
        return await message.answer("Usage: /reply <ticket_id> <message>")
    tid, text = int(parts[0]), parts[1]
    with db() as con:
        row = con.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
        if not row:
            return await message.answer("Ticket not found.")
        con.execute("UPDATE tickets SET reply=?, status='answered' WHERE id=?", (text, tid))
    try:
        await bot.send_message(row["user_id"], f"💬 Support reply (ticket #{tid})\n\n{text}")
        await message.answer(f"✅ Reply sent for ticket #{tid}.")
    except Exception:
        await message.answer("Saved, but the user could not be reached.")


@dp.message(Command("close"))
async def close_ticket(message: Message, command: CommandObject):
    if not staff_only(message):
        return
    arg = (command.args or "").strip()
    if not arg.isdigit():
        return await message.answer("Usage: /close <ticket_id>")
    with db() as con:
        cur = con.execute("UPDATE tickets SET status='closed' WHERE id=?", (int(arg),))
        row = con.execute("SELECT user_id FROM tickets WHERE id=?", (int(arg),)).fetchone()
    if not cur.rowcount:
        return await message.answer("Ticket not found.")
    await message.answer(f"✅ Ticket #{arg} closed.")
    try:
        await bot.send_message(row["user_id"], f"✅ Your ticket #{arg} was closed.")
    except Exception:
        pass

# ------------------------------------------------ posting to channels/groups

async def post_results(sent, target, result):
    await asyncio.sleep(45)
    won = result >= target
    for chat_id, mid in sent:
        try:
            await bot.send_message(
                chat_id,
                f"🏁 Round crashed at {result}x\n{'✅ WIN' if won else '❌ LOSS'}",
                reply_to_message_id=mid,
            )
        except Exception:
            pass


async def post_signal_to_targets():
    ts = targets()
    if not ts:
        return None
    risk = random.choice(list(RISK))
    target, confidence = make_signal(risk)
    result = random_multiplier()
    text = (
        "🧪 Crash Signal · simulated\n\n"
        f"✈️ Cash out at: {target}x\n"
        f"📈 Confidence: {confidence}%\n"
        f"🎚 Mode: {RISK[risk]['label']}\n"
        "⏱ Enter the next round"
    )
    kb = None
    if BOT["username"]:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            ubtn("🤖 Get your signal", f"https://t.me/{BOT['username']}", "success")
        ]])
    sent = []
    for t in ts:
        try:
            m = await bot.send_message(int(t["chat_id"]), text, reply_markup=kb)
            sent.append((int(t["chat_id"]), m.message_id))
        except Exception as e:
            print(f"post failed for {t['chat_id']}: {e}")
    if sent:
        task = asyncio.create_task(post_results(sent, target, result))
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)
    return len(sent), len(ts)


@dp.message(Command("postsignal"))
async def post_signal_cmd(message: Message):
    if not staff_only(message):
        return
    res = await post_signal_to_targets()
    if res is None:
        return await message.answer("No channels or groups added yet.")
    await message.answer(f"📤 Signal posted to {res[0]}/{res[1]} channels/groups. Result follows in 45s.")


@dp.message(Command("autopost"))
async def autopost_cmd(message: Message, command: CommandObject):
    if not staff_only(message):
        return
    arg = (command.args or "").strip().lower()
    if arg == "off":
        set_setting("autopost", 0)
        return await message.answer("⏹ Auto-posting is off.")
    if arg.isdigit() and int(arg) >= 1:
        set_setting("autopost", int(arg))
        return await message.answer(f"▶️ Posting a signal to all channels/groups every {int(arg)} minute(s).")
    current = int(get_setting("autopost", "0") or 0)
    await message.answer(
        f"Auto-post is {'every ' + str(current) + ' min' if current else 'off'}.\n"
        "Usage: /autopost <minutes> or /autopost off"
    )


async def autopost_loop():
    last = 0.0
    while True:
        await asyncio.sleep(15)
        try:
            minutes = int(get_setting("autopost", "0") or 0)
            if minutes > 0 and time.time() - last >= minutes * 60:
                last = time.time()
                await post_signal_to_targets()
        except Exception as e:
            print(f"autopost error: {e}")


@dp.chat_member()
async def membership_changed(event: ChatMemberUpdated):
    if str(event.chat.id) not in {t["chat_id"] for t in targets()}:
        return
    was = event.old_chat_member.status in ("member", "administrator", "creator", "restricted")
    now = event.new_chat_member.status in ("member", "administrator", "creator", "restricted")
    uid = event.new_chat_member.user.id
    joined_cache.pop(uid, None)
    if was and not now:
        try:
            await bot.send_message(
                uid,
                "⛔ You left a required channel or group. Join all required targets again to use this bot.",
                reply_markup=join_kb(await missing_targets(uid)),
            )
        except Exception:
            pass

# --------------------------------------------------- support message intake
# Keep this handler LAST so menu buttons and commands are matched first.

@dp.message(F.chat.type == "private", F.text & ~F.text.startswith("/"))
async def text_fallback(message: Message):
    uid = message.from_user.id
    kind = support_waiting.pop(uid, None)
    if not kind:
        return await message.answer("Use the menu below 👇", reply_markup=MAIN_KB)
    save_user(message.from_user)
    with db() as con:
        cur = con.execute(
            "INSERT INTO tickets(user_id,kind,message,created_at) VALUES(?,?,?,?)",
            (uid, kind, message.text, int(time.time())),
        )
        tid = cur.lastrowid
    await message.answer(
        f"✅ Ticket #{tid} created. We'll reply here as soon as possible.", reply_markup=MAIN_KB
    )
    label = "🐞 Bug report" if kind == "bug" else "💬 Support message"
    note = (
        f"{label} · ticket #{tid}\n"
        f"From: {display_name(message.from_user)} ({uid})\n\n{message.text}\n\n"
        f"Reply with: /reply {tid} your answer"
    )
    for sid in staff_ids():
        try:
            await bot.send_message(sid, note)
        except Exception:
            pass

# ----------------------------------------------------------------- startup

async def on_startup(app):
    if not RENDER_EXTERNAL_URL:
        raise RuntimeError("Set RENDER_EXTERNAL_URL to your Render service URL.")
    for oid in OWNER_IDS:
        if oid != ADMIN_ID:
            with db() as con:
                con.execute(
                    "INSERT OR IGNORE INTO owners(user_id,added_by,created_at) VALUES(?,?,?)",
                    (oid, ADMIN_ID, int(time.time())),
                )
    for entry in FORCE_JOIN:
        ref, _, invite = entry.partition("|")
        try:
            save_target(await resolve_target(ref, invite.strip() or None))
        except Exception as e:
            print(f"[force-join] could not seed {ref}: {e}")
    BOT["username"] = (await bot.get_me()).username or ""
    public = [
        BotCommand(command="start", description="Start the bot"),
        BotCommand(command="signal", description="Get a new signal"),
        BotCommand(command="history", description="Your last signals"),
        BotCommand(command="mystats", description="Your hit rate and streaks"),
        BotCommand(command="leaderboard", description="Top players"),
        BotCommand(command="risk", description="Change risk level"),
        BotCommand(command="support", description="Help and tickets"),
        BotCommand(command="id", description="Show your Telegram ID"),
        BotCommand(command="help", description="Show commands"),
    ]
    staff = public + [
        BotCommand(command="stats", description="Bot statistics"),
        BotCommand(command="broadcast", description="Send an announcement"),
        BotCommand(command="listowner", description="List owners"),
        BotCommand(command="tickets", description="Open support tickets"),
        BotCommand(command="reply", description="Reply to a ticket"),
        BotCommand(command="close", description="Close a ticket"),
        BotCommand(command="addforcechannel", description="Require a channel"),
        BotCommand(command="addforcegroup", description="Require a group"),
        BotCommand(command="listforce", description="List required chats"),
        BotCommand(command="delchannel", description="Remove a required channel"),
        BotCommand(command="delgroup", description="Remove a required group"),
        BotCommand(command="postsignal", description="Post a signal to channels/groups"),
        BotCommand(command="autopost", description="Auto-post signals"),
    ]
    primary = staff + [
        BotCommand(command="addowner", description="Add an owner"),
        BotCommand(command="delowner", description="Remove an owner"),
    ]
    await bot.set_my_commands(public, scope=BotCommandScopeDefault())
    with db() as con:
        owner_ids = [r["user_id"] for r in con.execute("SELECT user_id FROM owners")]
    for oid in owner_ids:
        try:
            await bot.set_my_commands(staff, scope=BotCommandScopeChat(chat_id=oid))
        except Exception:
            pass
    await bot.set_my_commands(primary, scope=BotCommandScopeChat(chat_id=ADMIN_ID))

    webhook_url = f"{RENDER_EXTERNAL_URL}/telegram/{WEBHOOK_SECRET}"
    await bot.set_webhook(
        url=webhook_url,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=dp.resolve_used_update_types(),
    )
    app["autopost"] = asyncio.create_task(autopost_loop())
    print("Webhook registered and command menus configured.")


async def on_shutdown(app):
    task = app.get("autopost")
    if task:
        task.cancel()
    await bot.session.close()


def create_app():
    init_db()
    app = web.Application()
    app["bot"] = bot
    app["dispatcher"] = dp
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    SimpleRequestHandler(
        dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET
    ).register(app, path=f"/telegram/{WEBHOOK_SECRET}")
    setup_application(app, dp, bot=bot)

    async def health(request):
        return web.Response(text="Bot is running.")

    app.router.add_get("/", health)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=PORT)
