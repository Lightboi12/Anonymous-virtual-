import asyncio
import os
import random
import sqlite3
import time

from aiohttp import web
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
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

if not TOKEN:
    raise RuntimeError("Set the BOT_TOKEN environment variable.")

bot = Bot(TOKEN)
dp = Dispatcher()

MAIN_KB = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🎯 Get Signal")],
        [KeyboardButton(text="📜 History"), KeyboardButton(text="📊 My Stats")],
    ],
    resize_keyboard=True,
)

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
                created_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS signals(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                target REAL NOT NULL,
                confidence INTEGER NOT NULL,
                result REAL,
                created_at INTEGER NOT NULL
            );
            """
        )


def save_user(u):
    with db() as con:
        con.execute(
            "INSERT INTO users VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE "
            "SET username=excluded.username, first_name=excluded.first_name",
            (u.id, u.username, u.first_name, int(time.time())),
        )

# ------------------------------------------------------------ signal logic

def random_multiplier():
    """Crash-style multiplier: many low values, occasional high ones."""
    return round(min(max(1.0, 0.97 / (1 - random.random())), 200.0), 2)


def make_signal():
    target = round(random.uniform(1.30, 3.50), 2)
    confidence = random.randint(61, 94)
    return target, confidence


def signal_text(sig_id, target, confidence):
    return (
        f"🧪 Demo Signal #{sig_id}\n\n"
        f"✈️ Cash out at: {target}x\n"
        f"📈 Confidence: {confidence}%\n"
        f"⏱ Enter the next round"
    )


def reveal_kb(sig_id):
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔎 Reveal Result", callback_data=f"reveal:{sig_id}")]]
    )

# ---------------------------------------------------------------- handlers

@dp.message(CommandStart())
async def start(message: Message):
    save_user(message.from_user)
    await message.answer(
        "✈️ Aviator Signals\n\nTap 🎯 Get Signal to receive the next round's signal.",
        reply_markup=MAIN_KB,
    )


@dp.message(Command("help"))
async def help_cmd(message: Message):
    await message.answer(
        "🎯 /signal — get a new signal\n"
        "📜 /history — your last 10 signals\n"
        "📊 /mystats — your hit rate",
        reply_markup=MAIN_KB,
    )


@dp.message(Command("signal"))
@dp.message(F.text == "🎯 Get Signal")
async def get_signal(message: Message):
    save_user(message.from_user)
    target, confidence = make_signal()
    with db() as con:
        cur = con.execute(
            "INSERT INTO signals(user_id,target,confidence,created_at) VALUES(?,?,?,?)",
            (message.from_user.id, target, confidence, int(time.time())),
        )
        sig_id = cur.lastrowid
    await message.answer(signal_text(sig_id, target, confidence), reply_markup=reveal_kb(sig_id))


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
        signal_text(sig_id, row["target"], row["confidence"])
        + f"\n\n🏁 Round crashed at {result}x\n{'✅ WIN' if won else '❌ LOSS'}"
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
            "SELECT target, result FROM signals WHERE user_id=? AND result IS NOT NULL",
            (message.from_user.id,),
        ).fetchall()
    if not rows:
        return await message.answer("No finished signals yet.", reply_markup=MAIN_KB)
    wins = sum(1 for r in rows if r["result"] >= r["target"])
    await message.answer(
        f"📊 Your stats\n\nSignals: {len(rows)}\nWins: {wins}\n"
        f"Losses: {len(rows) - wins}\nHit rate: {wins / len(rows):.0%}",
        reply_markup=MAIN_KB,
    )


@dp.message(Command("myid"))
async def my_id(message: Message):
    await message.answer(f"Your Telegram ID: {message.from_user.id}")


@dp.message(Command("stats"))
async def admin_stats(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    with db() as con:
        users = con.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        total = con.execute("SELECT COUNT(*) n FROM signals").fetchone()["n"]
    await message.answer(f"👥 Users: {users}\n🎯 Signals generated: {total}")

# ----------------------------------------------------------------- startup

async def on_startup(app):
    if not RENDER_EXTERNAL_URL:
        raise RuntimeError("Set RENDER_EXTERNAL_URL to your Render service URL.")
    public_commands = [
        BotCommand(command="start", description="Start the bot"),
        BotCommand(command="signal", description="Get a new signal"),
        BotCommand(command="history", description="Your last signals"),
        BotCommand(command="mystats", description="Your hit rate"),
        BotCommand(command="help", description="Show commands"),
    ]
    await bot.set_my_commands(public_commands, scope=BotCommandScopeDefault())
    if ADMIN_ID:
        await bot.set_my_commands(
            public_commands + [BotCommand(command="stats", description="Global statistics")],
            scope=BotCommandScopeChat(chat_id=ADMIN_ID),
        )
    webhook_url = f"{RENDER_EXTERNAL_URL}/telegram/{WEBHOOK_SECRET}"
    info = await bot.get_webhook_info()
    if info.url != webhook_url:
        await bot.set_webhook(
            url=webhook_url,
            secret_token=WEBHOOK_SECRET,
            allowed_updates=dp.resolve_used_update_types(),
        )
    print("Webhook registered and command menus configured.")


async def on_shutdown(app):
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
