"""
VPN-бот на aiogram 3 (оплата через Telegram Stars).

Установка:   pip install "aiogram>=3.7" aiosqlite
Запуск:      BOT_TOKEN=123:ABC ADMIN_IDS=111,222 python bot.py
"""
import asyncio
import html
import logging
import os
import time
import uuid
from datetime import datetime

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, LabeledPrice, Message, PreCheckoutQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

BOT_TOKEN = os.getenv("BOT_TOKEN", "9048872218:AAHg4lSZk4YCPk2SYX5OrFWmCfBmlA3Niec")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "8988384090").split(",") if x.strip()}
SUPPORT = os.getenv("SUPPORT", "@your_support")
DB = "vpn.db"

# id: (название, дней, цена в Stars)
PLANS = {
    "m1": ("1 месяц", 30, 150),
    "m3": ("3 месяца", 90, 400),
    "m12": ("12 месяцев", 365, 1400),
}


# ───────────── VPN-бэкенд (подключи свою панель) ─────────────
async def create_vpn_key(user_id: int) -> str:
    """Заглушка. Здесь вызови API Marzban / 3x-ui / Outline и верни ссылку."""
    return f"vless://{uuid.uuid4()}@your-server.com:443?security=reality#VPN-{user_id}"


async def disable_vpn_key(user_id: int) -> None:
    """Заглушка: отключение ключа в панели при окончании подписки."""


# ───────────── База данных ─────────────
async def db_init():
    async with aiosqlite.connect(DB) as db:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY, username TEXT, created INTEGER,
                sub_until INTEGER DEFAULT 0, vpn_key TEXT);
            CREATE TABLE IF NOT EXISTS payments(
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
                plan TEXT, stars INTEGER, created INTEGER);
            """
        )
        await db.commit()


async def fetch(sql, args=(), one=False):
    async with aiosqlite.connect(DB) as db:
        async with db.execute(sql, args) as cur:
            return await cur.fetchone() if one else await cur.fetchall()


async def execute(sql, args=()):
    async with aiosqlite.connect(DB) as db:
        await db.execute(sql, args)
        await db.commit()


async def activate(user_id: int, days: int) -> tuple[int, str]:
    """Продлевает подписку, создаёт ключ при первой покупке."""
    row = await fetch("SELECT sub_until, vpn_key FROM users WHERE id=?", (user_id,), one=True)
    if row is None:
        await execute("INSERT INTO users(id, created) VALUES(?,?)", (user_id, int(time.time())))
        row = (0, None)
    until, key = row
    until = max(until or 0, int(time.time())) + days * 86400
    key = key or await create_vpn_key(user_id)
    await execute("UPDATE users SET sub_until=?, vpn_key=? WHERE id=?", (until, key, user_id))
    return until, key


def fmt(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M")


# ───────────── Клавиатуры ─────────────
def main_kb():
    b = InlineKeyboardBuilder()
    b.button(text="🛒 Купить подписку", callback_data="buy")
    b.button(text="👤 Мой профиль", callback_data="profile")
    b.button(text="📖 Инструкция", callback_data="help")
    b.button(text="💬 Поддержка", url=f"https://t.me/{SUPPORT.lstrip('@')}")
    b.adjust(1, 2, 1)
    return b.as_markup()


def back_kb():
    b = InlineKeyboardBuilder()
    b.button(text="⬅️ Назад", callback_data="menu")
    return b.as_markup()


def admin_kb():
    b = InlineKeyboardBuilder()
    b.button(text="📊 Статистика", callback_data="a:stats")
    b.button(text="🎁 Выдать подписку", callback_data="a:give")
    b.button(text="📢 Рассылка", callback_data="a:broadcast")
    b.adjust(1)
    return b.as_markup()


# ───────────── Пользовательская часть ─────────────
user = Router()


@user.message(CommandStart())
async def start(m: Message):
    await execute(
        "INSERT OR IGNORE INTO users(id, username, created) VALUES(?,?,?)",
        (m.from_user.id, m.from_user.username, int(time.time())),
    )
    await m.answer("👋 <b>Добро пожаловать в VPN!</b>\nБыстро, безопасно, без логов.", reply_markup=main_kb())


@user.callback_query(F.data == "menu")
async def menu(c: CallbackQuery):
    await c.message.edit_text("Главное меню:", reply_markup=main_kb())


@user.callback_query(F.data == "buy")
async def buy(c: CallbackQuery):
    b = InlineKeyboardBuilder()
    for pid, (name, _, price) in PLANS.items():
        b.button(text=f"{name} — {price} ⭐", callback_data=f"plan:{pid}")
    b.button(text="⬅️ Назад", callback_data="menu")
    b.adjust(1)
    await c.message.edit_text("Выбери тариф:", reply_markup=b.as_markup())


@user.callback_query(F.data.startswith("plan:"))
async def plan(c: CallbackQuery):
    pid = c.data.split(":")[1]
    name, days, price = PLANS[pid]
    await c.message.answer_invoice(
        title=f"VPN — {name}",
        description=f"Доступ к VPN на {days} дн.",
        payload=pid,
        currency="XTR",
        prices=[LabeledPrice(label=name, amount=price)],
        provider_token="",
    )
    await c.answer()


@user.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    await q.answer(ok=q.invoice_payload in PLANS)


@user.message(F.successful_payment)
async def paid(m: Message):
    pay = m.successful_payment
    name, days, _ = PLANS[pay.invoice_payload]
    until, key = await activate(m.from_user.id, days)
    await execute(
        "INSERT INTO payments(user_id, plan, stars, created) VALUES(?,?,?,?)",
        (m.from_user.id, pay.invoice_payload, pay.total_amount, int(time.time())),
    )
    await m.answer(
        f"✅ Оплачено: <b>{name}</b>\nАктивно до: <b>{fmt(until)}</b>\n\n"
        f"Твой ключ:\n<code>{html.escape(key)}</code>",
        reply_markup=main_kb(),
    )


@user.callback_query(F.data == "profile")
async def profile(c: CallbackQuery):
    row = await fetch("SELECT sub_until, vpn_key FROM users WHERE id=?", (c.from_user.id,), one=True)
    until, key = row if row else (0, None)
    if until > time.time():
        text = f"👤 ID: <code>{c.from_user.id}</code>\n✅ Подписка до: <b>{fmt(until)}</b>\n\n<code>{html.escape(key)}</code>"
    else:
        text = f"👤 ID: <code>{c.from_user.id}</code>\n❌ Подписки нет. Нажми «Купить подписку»."
    await c.message.edit_text(text, reply_markup=back_kb())


@user.callback_query(F.data == "help")
async def help_(c: CallbackQuery):
    await c.message.edit_text(
        "📖 <b>Как подключиться</b>\n"
        "1. Установи приложение (Hiddify, v2rayNG, Streisand).\n"
        "2. Скопируй ключ из профиля.\n"
        "3. Добавь его из буфера обмена и включи.",
        reply_markup=back_kb(),
    )


# ───────────── Админ-панель ─────────────
admin = Router()
admin.message.filter(F.from_user.id.in_(ADMIN_IDS))
admin.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))


class Admin(StatesGroup):
    give = State()
    broadcast = State()


@admin.message(Command("admin"))
async def admin_menu(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🛠 <b>Админ-панель</b>", reply_markup=admin_kb())


@admin.callback_query(F.data == "a:stats")
async def stats(c: CallbackQuery):
    now = int(time.time())
    total = (await fetch("SELECT COUNT(*) FROM users", one=True))[0]
    active = (await fetch("SELECT COUNT(*) FROM users WHERE sub_until>?", (now,), one=True))[0]
    stars, cnt = await fetch("SELECT COALESCE(SUM(stars),0), COUNT(*) FROM payments", one=True)
    await c.message.edit_text(
        f"📊 Пользователей: <b>{total}</b>\n✅ Активных подписок: <b>{active}</b>\n"
        f"💰 Платежей: <b>{cnt}</b> на <b>{stars} ⭐</b>",
        reply_markup=admin_kb(),
    )


@admin.callback_query(F.data == "a:give")
async def give_start(c: CallbackQuery, state: FSMContext):
    await state.set_state(Admin.give)
    await c.message.answer("Отправь: <code>user_id дней</code>\nНапример: <code>123456789 30</code>")
    await c.answer()


@admin.message(Admin.give)
async def give_do(m: Message, state: FSMContext, bot: Bot):
    try:
        uid, days = map(int, m.text.split())
    except ValueError:
        return await m.answer("Неверный формат. Пример: <code>123456789 30</code>")
    until, key = await activate(uid, days)
    await state.clear()
    await m.answer(f"✅ Пользователю {uid} выдано {days} дн. (до {fmt(until)})")
    try:
        await bot.send_message(uid, f"🎁 Тебе выдана подписка до {fmt(until)}", reply_markup=main_kb())
    except Exception:
        pass


@admin.callback_query(F.data == "a:broadcast")
async def bc_start(c: CallbackQuery, state: FSMContext):
    await state.set_state(Admin.broadcast)
    await c.message.answer("Отправь текст рассылки (или /admin для отмены):")
    await c.answer()


@admin.message(Admin.broadcast)
async def bc_do(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    ids = [r[0] for r in await fetch("SELECT id FROM users")]
    ok = 0
    for uid in ids:
        try:
            await bot.send_message(uid, m.text)
            ok += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    await m.answer(f"📢 Доставлено: {ok}/{len(ids)}")


# ───────────── Фоновая проверка истёкших подписок ─────────────
async def expire_loop():
    while True:
        rows = await fetch(
            "SELECT id FROM users WHERE sub_until>0 AND sub_until<?", (int(time.time()),)
        )
        for (uid,) in rows:
            await disable_vpn_key(uid)
            await execute("UPDATE users SET sub_until=0 WHERE id=?", (uid,))
        await asyncio.sleep(3600)


async def main():
    logging.basicConfig(level=logging.INFO)
    await db_init()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_routers(admin, user)
    asyncio.create_task(expire_loop())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
