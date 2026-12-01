"""
VPN-бот на aiogram 3.
Оплата: карта в рублях (Telegram Payments: ЮKassa и др.) + крипта через @send (Crypto Pay API).
Подписка выдаётся автоматически сразу после оплаты.

Переменные окружения:
  BOT_TOKEN       токен бота от @BotFather                         (обязательно)
  ADMIN_IDS       ID админов через запятую                         (обязательно)
  PROVIDER_TOKEN  токен платёжки: @BotFather → Bot Settings → Payments (для оплаты в рублях)
  CRYPTO_TOKEN    токен приложения: @send → Crypto Pay → Create App (для оплаты криптой)
  CRYPTO_API      по умолчанию https://pay.crypt.bot/api (тест: https://testnet-pay.crypt.bot/api)
  SUPPORT         @username поддержки (сообщения из бота уходят админам)
  TRIAL_DAYS      дней пробного периода (0 — отключить), по умолчанию 1
  REF_BONUS_DAYS  бонус пригласившему за первую оплату друга, по умолчанию 3

Если оставить PROVIDER_TOKEN или CRYPTO_TOKEN пустым — этот способ оплаты скрывается.
"""
import asyncio
import csv
import html
import io
import logging
import os
import time
import uuid
from datetime import datetime

import subprocess
import sys


def _ensure(requirement: str, module: str):
    """Если хостинг не поставил зависимости из requirements.txt — ставим сами при запуске."""
    try:
        __import__(module)
        return
    except ImportError:
        pass
    cmd = [sys.executable, "-m", "pip", "install", "-q", requirement]
    try:
        subprocess.check_call(cmd)
    except subprocess.CalledProcessError:
        subprocess.check_call(cmd + ["--break-system-packages"])


_ensure("aiogram>=3.7", "aiogram")
_ensure("aiosqlite", "aiosqlite")
_ensure("aiohttp", "aiohttp")

import aiohttp
import aiosqlite
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BufferedInputFile, CallbackQuery, LabeledPrice, Message, PreCheckoutQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

BOT_TOKEN = os.getenv("BOT_TOKEN", "9048872218:AAHg4lSZk4YCPk2SYX5OrFWmCfBmlA3Niec")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "8988384090").split(",") if x.strip()}
PROVIDER_TOKEN = os.getenv("PROVIDER_TOKEN", "")
CRYPTO_TOKEN = os.getenv("CRYPTO_TOKEN", "")
CRYPTO_API = os.getenv("CRYPTO_API", "https://pay.crypt.bot/api")
CRYPTO_ASSETS = "USDT,TON,BTC,ETH,LTC,TRX,USDC"
SUPPORT = os.getenv("SUPPORT", "@your_support")
TRIAL_DAYS = int(os.getenv("TRIAL_DAYS", "1"))
REF_BONUS_DAYS = int(os.getenv("REF_BONUS_DAYS", "3"))
DB = "vpn.db"

# id: (название, дней, цена в ₽)
PLANS = {
    "m1": ("1 месяц", 30, 199),
    "m3": ("3 месяца", 90, 499),
    "m12": ("12 месяцев", 365, 1590),
}

log = logging.getLogger("vpnbot")


# ───────────── VPN-бэкенд (подключи свою панель) ─────────────
async def provision_vpn(user_id: int, until: int, key: str | None) -> str:
    """ЗАГЛУШКА. Создай/включи/продли пользователя в панели (Marzban, 3x-ui, Outline)
    до времени `until` (unix) и верни ключ или ссылку-подписку."""
    return key or f"vless://{uuid.uuid4()}@your-server.com:443?security=reality#VPN-{user_id}"


async def disable_vpn_key(user_id: int) -> None:
    """ЗАГЛУШКА. Отключи пользователя в панели, когда подписка закончилась."""


# ───────────── База данных ─────────────
def now() -> int:
    return int(time.time())


def fmt(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M")


async def db_init():
    async with aiosqlite.connect(DB) as db:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY, username TEXT, created INTEGER,
                sub_until INTEGER DEFAULT 0, vpn_key TEXT,
                trial_used INTEGER DEFAULT 0, referred_by INTEGER, notified INTEGER DEFAULT 0,
                banned INTEGER DEFAULT 0, discount INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS payments(
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, plan TEXT,
                amount INTEGER, method TEXT, status TEXT DEFAULT 'pending',
                ext_id TEXT, created INTEGER, paid_at INTEGER);
            CREATE TABLE IF NOT EXISTS promos(
                code TEXT PRIMARY KEY, kind TEXT, value INTEGER, uses_left INTEGER);
            CREATE TABLE IF NOT EXISTS promo_uses(
                code TEXT, user_id INTEGER, PRIMARY KEY(code, user_id));
            """
        )
        await db.commit()


async def fetch(sql, args=(), one=False):
    async with aiosqlite.connect(DB) as db:
        async with db.execute(sql, args) as cur:
            return await cur.fetchone() if one else await cur.fetchall()


async def execute(sql, args=()) -> int:
    """Возвращает число изменённых строк."""
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute(sql, args)
        await db.commit()
        return cur.rowcount


async def insert(sql, args=()) -> int:
    """Возвращает id вставленной строки."""
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute(sql, args)
        await db.commit()
        return cur.lastrowid


async def ensure_user(uid: int, username: str | None) -> bool:
    return bool(await execute(
        "INSERT OR IGNORE INTO users(id, username, created) VALUES(?,?,?)", (uid, username, now())
    ))


async def activate(user_id: int, days: int) -> tuple[int, str]:
    """Продлевает подписку на N дней (от текущего конца, если она активна)."""
    await ensure_user(user_id, None)
    until, key = await fetch("SELECT sub_until, vpn_key FROM users WHERE id=?", (user_id,), one=True)
    until = max(until or 0, now()) + days * 86400
    key = await provision_vpn(user_id, until, key)
    await execute(
        "UPDATE users SET sub_until=?, vpn_key=?, notified=0 WHERE id=?", (until, key, user_id)
    )
    return until, key


async def safe_send(bot: Bot, uid: int, text: str, kb=None):
    try:
        await bot.send_message(uid, text, reply_markup=kb)
        return True
    except Exception:
        return False


async def price_for(uid: int, plan_id: str) -> tuple[int, int]:
    """Цена тарифа с учётом скидки по промокоду: (цена, процент скидки)."""
    base = PLANS[plan_id][2]
    row = await fetch("SELECT discount FROM users WHERE id=?", (uid,), one=True)
    disc = row[0] if row else 0
    return max(1, round(base * (100 - disc) / 100)), disc


class BanMiddleware(BaseMiddleware):
    """Игнорирует любые действия забаненных пользователей."""

    async def __call__(self, handler, event, data):
        u = data.get("event_from_user")
        if u and u.id not in ADMIN_IDS:
            row = await fetch("SELECT banned FROM users WHERE id=?", (u.id,), one=True)
            if row and row[0]:
                return None
        return await handler(event, data)


# ───────────── Оплата: общая логика ─────────────
async def finalize(bot: Bot, pid: int, ext_id: str | None = None) -> bool:
    """Помечает платёж оплаченным и выдаёт подписку. Идемпотентно: повторный вызов ничего не сделает."""
    changed = await execute(
        "UPDATE payments SET status='paid', paid_at=?, ext_id=COALESCE(?, ext_id) "
        "WHERE id=? AND status='pending'",
        (now(), ext_id, pid),
    )
    if not changed:
        return False
    uid, plan, amount, method = await fetch(
        "SELECT user_id, plan, amount, method FROM payments WHERE id=?", (pid,), one=True
    )
    name, days, base_price = PLANS[plan]
    until, key = await activate(uid, days)
    if amount < base_price:  # была применена скидка по промокоду
        await execute("UPDATE users SET discount=0 WHERE id=?", (uid,))
    for admin_id in ADMIN_IDS:
        await safe_send(bot, admin_id, f"💰 Оплата {amount} ₽ ({method}) — {name}, user <code>{uid}</code>")
    await safe_send(
        bot, uid,
        f"✅ Оплата получена: <b>{name}</b>\nПодписка активна до <b>{fmt(until)}</b>\n\n"
        f"Твой ключ:\n<code>{html.escape(key)}</code>",
        main_kb(),
    )
    # реферальный бонус за первую оплату приглашённого
    paid_cnt = (await fetch("SELECT COUNT(*) FROM payments WHERE user_id=? AND status='paid'", (uid,), one=True))[0]
    ref = (await fetch("SELECT referred_by FROM users WHERE id=?", (uid,), one=True))[0]
    if ref and paid_cnt == 1 and REF_BONUS_DAYS > 0:
        await activate(ref, REF_BONUS_DAYS)
        await safe_send(bot, ref, f"🎉 Твой друг оплатил подписку, тебе +{REF_BONUS_DAYS} дн.!")
    return True


# ───────────── Оплата: Crypto Pay (@send) ─────────────
async def crypto_api(method: str, **params):
    headers = {"Crypto-Pay-API-Token": CRYPTO_TOKEN}
    async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as s:
        async with s.post(f"{CRYPTO_API}/{method}", json=params) as r:
            data = await r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Crypto Pay: {data.get('error')}")
    return data["result"]


async def poll_crypto(bot: Bot, only: int | None = None):
    """Проверяет неоплаченные крипто-счета и выдаёт подписки."""
    if not CRYPTO_TOKEN:
        return
    rows = await fetch(
        "SELECT id, ext_id FROM payments WHERE method='crypto' AND status='pending' "
        "AND ext_id IS NOT NULL AND created>? ORDER BY id DESC LIMIT 100",
        (now() - 7200,),
    )
    by_ext = {ext: pid for pid, ext in rows if only is None or pid == only}
    if not by_ext:
        return
    res = await crypto_api("getInvoices", invoice_ids=",".join(by_ext))
    for inv in res["items"] if isinstance(res, dict) else res:
        pid = by_ext.get(str(inv["invoice_id"]))
        if pid is None:
            continue
        if inv["status"] == "paid":
            await finalize(bot, pid)
        elif inv["status"] == "expired":
            await execute("UPDATE payments SET status='expired' WHERE id=? AND status='pending'", (pid,))


# ───────────── Клавиатуры ─────────────
def main_kb():
    b = InlineKeyboardBuilder()
    sizes = []
    if TRIAL_DAYS > 0:
        b.button(text=f"🎁 Попробовать бесплатно ({TRIAL_DAYS} дн.)", callback_data="trial")
        sizes.append(1)
    b.button(text="🛒 Купить / продлить", callback_data="buy")
    b.button(text="👤 Профиль", callback_data="profile")
    b.button(text="📖 Инструкция", callback_data="help")
    b.button(text="💬 Поддержка", callback_data="sup")
    b.adjust(*sizes, 1, 2, 1)
    return b.as_markup()


def back_kb():
    b = InlineKeyboardBuilder()
    b.button(text="⬅️ Назад", callback_data="menu")
    return b.as_markup()


def admin_kb():
    b = InlineKeyboardBuilder()
    b.button(text="📊 Статистика", callback_data="a:stats")
    b.button(text="🧾 Оплаты", callback_data="a:pays")
    b.button(text="🔎 Найти юзера", callback_data="a:find")
    b.button(text="🎁 Выдать подписку", callback_data="a:give")
    b.button(text="🏷 Промокоды", callback_data="a:promo")
    b.button(text="📢 Рассылка", callback_data="a:broadcast")
    b.button(text="📥 Экспорт CSV", callback_data="a:export")
    b.adjust(2, 2, 2, 1)
    return b.as_markup()


def profile_kb():
    b = InlineKeyboardBuilder()
    b.button(text="🏷 Промокод", callback_data="promo")
    b.button(text="🧾 Мои платежи", callback_data="hist")
    b.button(text="⬅️ Назад", callback_data="menu")
    b.adjust(2, 1)
    return b.as_markup()


def user_card_kb(uid: int):
    b = InlineKeyboardBuilder()
    b.button(text="🚫 Бан / разбан", callback_data=f"a:ban:{uid}")
    b.button(text="❌ Отозвать подписку", callback_data=f"a:rev:{uid}")
    b.button(text="✉️ Написать", callback_data=f"rep:{uid}")
    b.adjust(2, 1)
    return b.as_markup()


NOT_CMD = ~F.text.startswith("/")


# ───────────── Пользовательская часть ─────────────
user = Router()


@user.message(CommandStart())
async def start(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    is_new = await ensure_user(uid, m.from_user.username)
    arg = command.args or ""
    if is_new and arg.startswith("ref_") and arg[4:].isdigit():
        ref = int(arg[4:])
        if ref != uid and await fetch("SELECT 1 FROM users WHERE id=?", (ref,), one=True):
            await execute("UPDATE users SET referred_by=? WHERE id=?", (ref, uid))
    await m.answer("👋 <b>Добро пожаловать в VPN!</b>\nБыстро, безопасно, без логов.", reply_markup=main_kb())


@user.callback_query(F.data == "menu")
async def menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("Главное меню:", reply_markup=main_kb())


@user.callback_query(F.data == "trial")
async def trial(c: CallbackQuery):
    uid = c.from_user.id
    await ensure_user(uid, c.from_user.username)
    if not await execute("UPDATE users SET trial_used=1 WHERE id=? AND trial_used=0", (uid,)):
        return await c.answer("Пробный период уже использован", show_alert=True)
    until, key = await activate(uid, TRIAL_DAYS)
    await c.message.edit_text(
        f"🎁 Пробный доступ до <b>{fmt(until)}</b>\n\n<code>{html.escape(key)}</code>", reply_markup=back_kb()
    )


@user.callback_query(F.data == "buy")
async def buy(c: CallbackQuery):
    b = InlineKeyboardBuilder()
    for pid, (name, _, price) in PLANS.items():
        b.button(text=f"{name} — {price} ₽", callback_data=f"plan:{pid}")
    b.button(text="⬅️ Назад", callback_data="menu")
    b.adjust(1)
    await c.message.edit_text("Выбери тариф:", reply_markup=b.as_markup())


@user.callback_query(F.data.startswith("plan:"))
async def plan(c: CallbackQuery):
    pid = c.data.split(":")[1]
    name, days, _ = PLANS[pid]
    price, disc = await price_for(c.from_user.id, pid)
    b = InlineKeyboardBuilder()
    if PROVIDER_TOKEN:
        b.button(text="💳 Карта / СБП (₽)", callback_data=f"pay:{pid}:card")
    if CRYPTO_TOKEN:
        b.button(text="🪙 Криптовалюта (@send)", callback_data=f"pay:{pid}:crypto")
    b.button(text="⬅️ Назад", callback_data="buy")
    b.adjust(1)
    text = f"<b>{name}</b> — {price} ₽ ({days} дн.)" + (f"\n🏷 Скидка по промокоду: {disc}%" if disc else "") + "\nВыбери способ оплаты:"
    if not (PROVIDER_TOKEN or CRYPTO_TOKEN):
        text = "Оплата временно недоступна. Напиши в поддержку."
    await c.message.edit_text(text, reply_markup=b.as_markup())


@user.callback_query(F.data.startswith("pay:"))
async def pay(c: CallbackQuery):
    _, plan_id, method = c.data.split(":")
    name, days, _ = PLANS[plan_id]
    uid = c.from_user.id
    await ensure_user(uid, c.from_user.username)
    price, _ = await price_for(uid, plan_id)
    pid = await insert(
        "INSERT INTO payments(user_id, plan, amount, method, created) VALUES(?,?,?,?,?)",
        (uid, plan_id, price, method, now()),
    )
    if method == "card":
        await c.message.answer_invoice(
            title=f"VPN — {name}",
            description=f"Доступ к VPN на {days} дн. Подписка активируется автоматически.",
            payload=f"pay:{pid}",
            provider_token=PROVIDER_TOKEN,
            currency="RUB",
            prices=[LabeledPrice(label=name, amount=price * 100)],
        )
        return await c.answer()

    try:
        me = await c.bot.me()
        inv = await crypto_api(
            "createInvoice",
            currency_type="fiat", fiat="RUB", amount=f"{price:.2f}",
            accepted_assets=CRYPTO_ASSETS,
            description=f"VPN — {name}", payload=str(pid), expires_in=3600,
            paid_btn_name="openBot", paid_btn_url=f"https://t.me/{me.username}",
        )
    except Exception:
        log.exception("createInvoice failed")
        await execute("UPDATE payments SET status='failed' WHERE id=?", (pid,))
        return await c.answer("Не удалось создать счёт, попробуй позже", show_alert=True)

    await execute("UPDATE payments SET ext_id=? WHERE id=?", (str(inv["invoice_id"]), pid))
    b = InlineKeyboardBuilder()
    b.button(text="🪙 Оплатить в @send", url=inv["bot_invoice_url"])
    b.button(text="🔄 Я оплатил", callback_data=f"chk:{pid}")
    b.adjust(1)
    await c.message.edit_text(
        f"Счёт на <b>{price} ₽</b> ({name}) создан, действует 1 час.\n"
        "После оплаты подписка придёт сама — обычно в течение минуты.",
        reply_markup=b.as_markup(),
    )


@user.callback_query(F.data.startswith("chk:"))
async def check(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    row = await fetch("SELECT user_id FROM payments WHERE id=?", (pid,), one=True)
    if not row or row[0] != c.from_user.id:
        return await c.answer("Платёж не найден", show_alert=True)
    try:
        await poll_crypto(c.bot, only=pid)
    except Exception:
        log.exception("poll failed")
    status = (await fetch("SELECT status FROM payments WHERE id=?", (pid,), one=True))[0]
    if status == "paid":
        await c.answer("Оплачено ✅")
    elif status == "expired":
        await c.answer("Счёт истёк, создай новый", show_alert=True)
    else:
        await c.answer("Оплата пока не найдена. Попробуй через минуту.", show_alert=True)


@user.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    try:
        pid = int(q.invoice_payload.split(":")[1])
        row = await fetch("SELECT status, amount FROM payments WHERE id=?", (pid,), one=True)
        ok = bool(row) and row[0] == "pending" and row[1] * 100 == q.total_amount
    except Exception:
        ok = False
    await q.answer(ok=ok, error_message=None if ok else "Счёт устарел, создай новый")


@user.message(F.successful_payment)
async def paid(m: Message):
    sp = m.successful_payment
    pid = int(sp.invoice_payload.split(":")[1])
    await finalize(m.bot, pid, ext_id=sp.telegram_payment_charge_id)


@user.callback_query(F.data == "profile")
async def profile(c: CallbackQuery):
    uid = c.from_user.id
    await ensure_user(uid, c.from_user.username)
    until, key = await fetch("SELECT sub_until, vpn_key FROM users WHERE id=?", (uid,), one=True)
    refs = (await fetch("SELECT COUNT(*) FROM users WHERE referred_by=?", (uid,), one=True))[0]
    me = await c.bot.me()
    if until > now():
        status = f"✅ Подписка до <b>{fmt(until)}</b>\n\n<code>{html.escape(key)}</code>"
    else:
        status = "❌ Подписки нет."
    await c.message.edit_text(
        f"👤 ID: <code>{uid}</code>\n{status}\n\n"
        f"👥 Приглашено: {refs}\nТвоя ссылка (+{REF_BONUS_DAYS} дн. за каждого, кто оплатит):\n"
        f"<code>https://t.me/{me.username}?start=ref_{uid}</code>",
        reply_markup=profile_kb(),
    )


@user.callback_query(F.data == "help")
async def help_(c: CallbackQuery):
    await c.message.edit_text(
        "📖 <b>Как подключиться</b>\n"
        "1. Установи приложение (Hiddify, v2rayNG, Streisand).\n"
        "2. Скопируй ключ из профиля.\n"
        "3. Добавь его из буфера обмена и включи.",
        reply_markup=back_kb(),
    )


class UserForm(StatesGroup):
    promo = State()
    support = State()


@user.callback_query(F.data == "hist")
async def hist(c: CallbackQuery):
    rows = await fetch(
        "SELECT plan, amount, method, paid_at FROM payments WHERE user_id=? AND status='paid' "
        "ORDER BY id DESC LIMIT 10", (c.from_user.id,),
    )
    lines = [f"{fmt(t)} — {PLANS[p][0]}, {a} ₽ ({'карта' if m == 'card' else 'крипта'})" for p, a, m, t in rows]
    await c.message.edit_text("🧾 <b>Последние платежи</b>\n" + ("\n".join(lines) or "Платежей пока нет."),
                              reply_markup=back_kb())


@user.callback_query(F.data == "promo")
async def promo_ask(c: CallbackQuery, state: FSMContext):
    await state.set_state(UserForm.promo)
    await c.message.answer("🏷 Введи промокод (отмена — /start):")
    await c.answer()


@user.message(UserForm.promo, F.text, NOT_CMD)
async def promo_apply(m: Message, state: FSMContext):
    code, uid = m.text.strip().upper(), m.from_user.id
    await state.clear()
    row = await fetch("SELECT kind, value FROM promos WHERE code=?", (code,), one=True)
    if not row:
        return await m.answer("❌ Промокод не найден.", reply_markup=main_kb())
    if not await execute("INSERT OR IGNORE INTO promo_uses VALUES(?,?)", (code, uid)):
        return await m.answer("Ты уже использовал этот промокод.", reply_markup=main_kb())
    if not await execute("UPDATE promos SET uses_left=uses_left-1 WHERE code=? AND uses_left>0", (code,)):
        await execute("DELETE FROM promo_uses WHERE code=? AND user_id=?", (code, uid))
        return await m.answer("❌ Промокод закончился.", reply_markup=main_kb())
    kind, value = row
    if kind == "days":
        until, _ = await activate(uid, value)
        await m.answer(f"🎉 Промокод активирован: +{value} дн. Подписка до {fmt(until)}", reply_markup=main_kb())
    else:
        await execute("UPDATE users SET discount=? WHERE id=?", (value, uid))
        await m.answer(f"🎉 Скидка {value}% на следующую покупку!", reply_markup=main_kb())


@user.callback_query(F.data == "sup")
async def sup_ask(c: CallbackQuery, state: FSMContext):
    await state.set_state(UserForm.support)
    await c.message.answer(f"✍️ Опиши проблему одним сообщением — оно уйдёт в поддержку ({SUPPORT}).\nОтмена — /start")
    await c.answer()


@user.message(UserForm.support, F.text, NOT_CMD)
async def sup_send(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    b = InlineKeyboardBuilder()
    b.button(text="↩️ Ответить", callback_data=f"rep:{m.from_user.id}")
    for admin_id in ADMIN_IDS:
        await safe_send(
            bot, admin_id,
            f"📩 От <code>{m.from_user.id}</code> @{m.from_user.username or '—'}:\n\n{html.escape(m.text)}",
            b.as_markup(),
        )
    await m.answer("✅ Отправлено. Ответ придёт сюда.", reply_markup=main_kb())


# ───────────── Админ-панель ─────────────
admin = Router()
admin.message.filter(F.from_user.id.in_(ADMIN_IDS))
admin.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))


class Admin(StatesGroup):
    give = State()
    find = State()
    broadcast = State()
    promo = State()
    reply = State()


@admin.message(Command("admin"))
async def admin_menu(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🛠 <b>Админ-панель</b>", reply_markup=admin_kb())


@admin.callback_query(F.data == "a:stats")
async def stats(c: CallbackQuery):
    t = now()
    midnight = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    total = (await fetch("SELECT COUNT(*) FROM users", one=True))[0]
    new_today = (await fetch("SELECT COUNT(*) FROM users WHERE created>=?", (midnight,), one=True))[0]
    active = (await fetch("SELECT COUNT(*) FROM users WHERE sub_until>?", (t,), one=True))[0]
    by_method = await fetch(
        "SELECT method, COUNT(*), COALESCE(SUM(amount),0) FROM payments WHERE status='paid' GROUP BY method"
    )
    today_sum = (await fetch(
        "SELECT COALESCE(SUM(amount),0) FROM payments WHERE status='paid' AND paid_at>=?", (midnight,), one=True
    ))[0]
    names = {"card": "💳 Карта", "crypto": "🪙 Крипта"}
    lines = [f"{names.get(m, m)}: {n} шт. / {s} ₽" for m, n, s in by_method] or ["платежей нет"]
    await c.message.edit_text(
        f"📊 <b>Статистика</b>\n👥 Пользователей: {total} (+{new_today} сегодня)\n"
        f"✅ Активных подписок: {active}\n💰 Выручка сегодня: {today_sum} ₽\n\n" + "\n".join(lines),
        reply_markup=admin_kb(),
    )


@admin.callback_query(F.data == "a:find")
async def find_start(c: CallbackQuery, state: FSMContext):
    await state.set_state(Admin.find)
    await c.message.answer("Отправь ID пользователя:")
    await c.answer()


@admin.message(Admin.find, F.text, NOT_CMD)
async def find_do(m: Message, state: FSMContext):
    if not m.text.strip().isdigit():
        return await m.answer("Нужен числовой ID.")
    uid = int(m.text)
    row = await fetch(
        "SELECT username, created, sub_until, trial_used, referred_by, banned FROM users WHERE id=?", (uid,), one=True
    )
    await state.clear()
    if not row:
        return await m.answer("Пользователь не найден.", reply_markup=admin_kb())
    uname, created, until, trial, ref, banned = row
    spent, cnt = await fetch(
        "SELECT COALESCE(SUM(amount),0), COUNT(*) FROM payments WHERE user_id=? AND status='paid'", (uid,), one=True
    )
    await m.answer(
        f"👤 <code>{uid}</code> @{uname or '—'}\nРегистрация: {fmt(created)}\n"
        f"Подписка: {'до ' + fmt(until) if until > now() else 'нет'}\n"
        f"Пробный использован: {'да' if trial else 'нет'}\nПригласил: {ref or '—'}\n"
        f"Оплат: {cnt} на {spent} ₽" + ("\n🚫 <b>Забанен</b>" if banned else ""),
        reply_markup=user_card_kb(uid),
    )


@admin.callback_query(F.data == "a:give")
async def give_start(c: CallbackQuery, state: FSMContext):
    await state.set_state(Admin.give)
    await c.message.answer("Отправь: <code>user_id дней</code>\nНапример: <code>123456789 30</code>")
    await c.answer()


@admin.message(Admin.give, F.text, NOT_CMD)
async def give_do(m: Message, state: FSMContext, bot: Bot):
    try:
        uid, days = map(int, m.text.split())
    except ValueError:
        return await m.answer("Неверный формат. Пример: <code>123456789 30</code>")
    until, _ = await activate(uid, days)
    await state.clear()
    await m.answer(f"✅ Пользователю {uid} выдано {days} дн. (до {fmt(until)})", reply_markup=admin_kb())
    await safe_send(bot, uid, f"🎁 Тебе выдана подписка до {fmt(until)}", main_kb())


@admin.callback_query(F.data == "a:broadcast")
async def bc_segment(c: CallbackQuery):
    b = InlineKeyboardBuilder()
    b.button(text="👥 Всем", callback_data="a:bc:all")
    b.button(text="✅ С подпиской", callback_data="a:bc:active")
    b.button(text="❌ Без подписки", callback_data="a:bc:expired")
    b.adjust(1)
    await c.message.answer("Кому отправить?", reply_markup=b.as_markup())
    await c.answer()


@admin.callback_query(F.data.startswith("a:bc:"))
async def bc_start(c: CallbackQuery, state: FSMContext):
    await state.set_state(Admin.broadcast)
    await state.update_data(seg=c.data.split(":")[2])
    await c.message.answer("Отправь текст рассылки (/admin — отмена):")
    await c.answer()


@admin.message(Admin.broadcast, F.text, NOT_CMD)
async def bc_do(m: Message, state: FSMContext, bot: Bot):
    seg = (await state.get_data()).get("seg", "all")
    await state.clear()
    cond = {"all": "1=1", "active": f"sub_until>{now()}", "expired": f"sub_until<={now()}"}[seg]
    ids = [r[0] for r in await fetch(f"SELECT id FROM users WHERE banned=0 AND {cond}")]
    ok = 0
    for uid in ids:
        ok += await safe_send(bot, uid, m.text)
        await asyncio.sleep(0.05)
    await m.answer(f"📢 Доставлено: {ok}/{len(ids)}", reply_markup=admin_kb())


@admin.callback_query(F.data == "a:pays")
async def last_pays(c: CallbackQuery):
    rows = await fetch(
        "SELECT user_id, plan, amount, method, paid_at FROM payments WHERE status='paid' ORDER BY id DESC LIMIT 15"
    )
    lines = [f"{fmt(t)} · <code>{u}</code> · {PLANS[p][0]} · {a} ₽ · {m}" for u, p, a, m, t in rows]
    await c.message.edit_text("🧾 <b>Последние оплаты</b>\n" + ("\n".join(lines) or "пока нет"), reply_markup=admin_kb())


@admin.callback_query(F.data == "a:export")
async def export(c: CallbackQuery):
    rows = await fetch("SELECT id, username, created, sub_until, trial_used, referred_by, banned FROM users")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "username", "created", "sub_until", "trial_used", "referred_by", "banned"])
    w.writerows(rows)
    await c.message.answer_document(BufferedInputFile(buf.getvalue().encode("utf-8-sig"), "users.csv"))
    await c.answer()


@admin.callback_query(F.data.startswith("a:ban:"))
async def ban_toggle(c: CallbackQuery):
    uid = int(c.data.split(":")[2])
    await execute("UPDATE users SET banned=1-banned WHERE id=?", (uid,))
    banned = (await fetch("SELECT banned FROM users WHERE id=?", (uid,), one=True))[0]
    await c.answer("🚫 Забанен" if banned else "✅ Разбанен", show_alert=True)


@admin.callback_query(F.data.startswith("a:rev:"))
async def revoke(c: CallbackQuery):
    uid = int(c.data.split(":")[2])
    await disable_vpn_key(uid)
    await execute("UPDATE users SET sub_until=0 WHERE id=?", (uid,))
    await c.answer("Подписка отозвана", show_alert=True)


@admin.callback_query(F.data == "a:promo")
async def promo_start(c: CallbackQuery, state: FSMContext):
    rows = await fetch("SELECT code, kind, value, uses_left FROM promos ORDER BY rowid DESC LIMIT 10")
    lst = "\n".join(f"<code>{r[0]}</code> {r[1]} {r[2]} (осталось {r[3]})" for r in rows) or "пока нет"
    await state.set_state(Admin.promo)
    await c.message.answer(
        f"🏷 <b>Промокоды</b>\n{lst}\n\nСоздать: <code>КОД тип значение лимит</code>\n"
        "Скидка: <code>SALE percent 20 100</code>\nБонус дней: <code>GIFT days 7 50</code>"
    )
    await c.answer()


@admin.message(Admin.promo, F.text, NOT_CMD)
async def promo_do(m: Message, state: FSMContext):
    try:
        code, kind, value, uses = m.text.split()
        value, uses = int(value), int(uses)
        assert kind in ("days", "percent") and value > 0 and uses > 0 and (kind == "days" or value <= 90)
    except Exception:
        return await m.answer("Неверный формат. Пример: <code>SALE percent 20 100</code>")
    await execute("INSERT OR REPLACE INTO promos VALUES(?,?,?,?)", (code.upper(), kind, value, uses))
    await state.clear()
    await m.answer(f"✅ Промокод <code>{code.upper()}</code> создан", reply_markup=admin_kb())


@admin.callback_query(F.data.startswith("rep:"))
async def reply_start(c: CallbackQuery, state: FSMContext):
    await state.set_state(Admin.reply)
    await state.update_data(uid=int(c.data.split(":")[1]))
    await c.message.answer("Напиши сообщение пользователю (/admin — отмена):")
    await c.answer()


@admin.message(Admin.reply, F.text, NOT_CMD)
async def reply_do(m: Message, state: FSMContext, bot: Bot):
    uid = (await state.get_data())["uid"]
    await state.clear()
    ok = await safe_send(bot, uid, f"💬 <b>Поддержка:</b>\n{html.escape(m.text)}")
    await m.answer("✅ Отправлено" if ok else "Не удалось доставить")


# ───────────── Фоновые задачи ─────────────
async def crypto_loop(bot: Bot):
    while True:
        try:
            await poll_crypto(bot)
        except Exception:
            log.exception("crypto poll")
        await asyncio.sleep(20)


async def maintenance_loop(bot: Bot):
    while True:
        try:
            t = now()
            for (uid,) in await fetch("SELECT id FROM users WHERE sub_until>0 AND sub_until<?", (t,)):
                await disable_vpn_key(uid)
                await execute("UPDATE users SET sub_until=0 WHERE id=?", (uid,))
                await safe_send(bot, uid, "⌛ Подписка закончилась. Продли её в меню.", main_kb())
            for (uid,) in await fetch(
                "SELECT id FROM users WHERE sub_until>? AND sub_until<? AND notified=0", (t, t + 86400)
            ):
                await execute("UPDATE users SET notified=1 WHERE id=?", (uid,))
                await safe_send(bot, uid, "⏰ Подписка закончится меньше чем через сутки. Продли в меню.", main_kb())
        except Exception:
            log.exception("maintenance")
        await asyncio.sleep(600)


async def main():
    logging.basicConfig(level=logging.INFO)
    await db_init()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher(storage=MemoryStorage())
    dp.update.outer_middleware(BanMiddleware())
    dp.include_routers(admin, user)
    asyncio.create_task(crypto_loop(bot))
    asyncio.create_task(maintenance_loop(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
