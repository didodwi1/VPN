"""
VPN-бот на aiogram 3.
Оплата: карта в рублях (Telegram Payments: ЮKassa и др.) + крипта через @send (Crypto Pay API).
Подписка выдаётся автоматически сразу после оплаты.

Переменные окружения:
  BOT_TOKEN       токен бота от @BotFather                         (обязательно)
  ADMIN_IDS       ID владельцев через запятую (владелец добавляет других админов прямо в боте)
  PROVIDER_TOKEN  токен платёжки: @BotFather → Bot Settings → Payments (для оплаты в рублях)
  CRYPTO_TOKEN    токен приложения: @send → Crypto Pay → Create App (для оплаты криптой)
  CRYPTO_API      по умолчанию https://pay.crypt.bot/api (тест: https://testnet-pay.crypt.bot/api)
  SUPPORT         @username поддержки (сообщения из бота уходят админам)
  TRIAL_DAYS      дней пробного периода (0 — отключить), по умолчанию 1
  REF_BONUS_DAYS  бонус пригласившему за первую оплату друга, по умолчанию 3
  DB_PATH         путь к файлу базы (для постоянного хранилища, напр. /data/vpn.db)

Если оставить PROVIDER_TOKEN или CRYPTO_TOKEN пустым — этот способ оплаты скрывается.
"""
import asyncio
import csv
import html
import io
import logging
import sqlite3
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
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, LabeledPrice, Message, PreCheckoutQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

BOT_TOKEN = os.getenv("BOT_TOKEN", "9048872218:AAHg4lSZk4YCPk2SYX5OrFWmCfBmlA3Niec")
OWNER_IDS = {int(x) for x in (os.getenv("OWNER_IDS") or os.getenv("ADMIN_IDS", "8988384090")).split(",") if x.strip()}
ADMIN_IDS = set(OWNER_IDS)  # владельцы + админы из БД (подгружаются при старте, меняются на лету)
PROVIDER_TOKEN = os.getenv("PROVIDER_TOKEN", "")
CRYPTO_TOKEN = os.getenv("CRYPTO_TOKEN", "")
CRYPTO_API = os.getenv("CRYPTO_API", "https://pay.crypt.bot/api")
CRYPTO_ASSETS = "USDT,TON,BTC,ETH,LTC,TRX,USDC"
SUPPORT = os.getenv("SUPPORT", "@your_support")
TRIAL_DAYS = int(os.getenv("TRIAL_DAYS", "1"))
REF_BONUS_DAYS = int(os.getenv("REF_BONUS_DAYS", "3"))
DB = os.getenv("DB_PATH", "vpn.db")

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
    os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
    async with aiosqlite.connect(DB) as db:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY, username TEXT, created INTEGER,
                sub_until INTEGER DEFAULT 0, vpn_key TEXT,
                trial_used INTEGER DEFAULT 0, referred_by INTEGER, notified INTEGER DEFAULT 0,
                banned INTEGER DEFAULT 0, discount INTEGER DEFAULT 0, last_seen INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS payments(
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, plan TEXT,
                amount INTEGER, method TEXT, status TEXT DEFAULT 'pending',
                ext_id TEXT, created INTEGER, paid_at INTEGER);
            CREATE TABLE IF NOT EXISTS promos(
                code TEXT PRIMARY KEY, kind TEXT, value INTEGER, uses_left INTEGER);
            CREATE TABLE IF NOT EXISTS promo_uses(
                code TEXT, user_id INTEGER, PRIMARY KEY(code, user_id));
            CREATE TABLE IF NOT EXISTS subs(
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, source TEXT,
                days INTEGER, started INTEGER, until INTEGER, payment_id INTEGER, created INTEGER);
            CREATE TABLE IF NOT EXISTS events(
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, kind TEXT,
                info TEXT, created INTEGER);
            CREATE TABLE IF NOT EXISTS admins(
                user_id INTEGER PRIMARY KEY, added_by INTEGER, created INTEGER);
            """
        )
        # миграции для баз, созданных старыми версиями бота
        for table, col, ddl in [
            ("users", "banned", "INTEGER DEFAULT 0"),
            ("users", "discount", "INTEGER DEFAULT 0"),
            ("users", "last_seen", "INTEGER DEFAULT 0"),
        ]:
            cur = await db.execute(f"PRAGMA table_info({table})")
            if col not in [r[1] for r in await cur.fetchall()]:
                await db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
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


async def activate(
    user_id: int, days: int, source: str = "admin", payment_id: int | None = None
) -> tuple[int, str]:
    """Продлевает подписку на N дней и записывает выдачу в историю (таблица subs).
    source: payment | trial | promo | referral | admin"""
    await ensure_user(user_id, None)
    old_until, key = await fetch("SELECT sub_until, vpn_key FROM users WHERE id=?", (user_id,), one=True)
    started = max(old_until or 0, now())
    until = started + days * 86400
    key = await provision_vpn(user_id, until, key)
    await execute(
        "UPDATE users SET sub_until=?, vpn_key=?, notified=0 WHERE id=?", (until, key, user_id)
    )
    await insert(
        "INSERT INTO subs(user_id, source, days, started, until, payment_id, created) VALUES(?,?,?,?,?,?,?)",
        (user_id, source, days, started, until, payment_id, now()),
    )
    return until, key


async def log_event(uid: int, kind: str, info: str = ""):
    await execute("INSERT INTO events(user_id, kind, info, created) VALUES(?,?,?,?)", (uid, kind, info, now()))


async def load_admins():
    """Владельцы из настроек + админы, которых добавили через бота."""
    ADMIN_IDS.clear()
    ADMIN_IDS.update(OWNER_IDS)
    ADMIN_IDS.update(r[0] for r in await fetch("SELECT user_id FROM admins"))


def left_str(until: int) -> str:
    sec = until - now()
    if sec <= 0:
        return "нет"
    d, h = divmod(sec // 3600, 24)
    return f"{d} дн. {h} ч."


async def user_stats(uid: int) -> dict | None:
    """Полная статистика по пользователю."""
    row = await fetch(
        "SELECT username, created, last_seen, sub_until, trial_used, referred_by, banned FROM users WHERE id=?",
        (uid,), one=True,
    )
    if not row:
        return None
    uname, created, last_seen, until, trial, ref, banned = row
    cnt, spent, first, last = await fetch(
        "SELECT COUNT(*), COALESCE(SUM(amount),0), MIN(paid_at), MAX(paid_at) "
        "FROM payments WHERE user_id=? AND status='paid'", (uid,), one=True,
    )
    days = dict(await fetch("SELECT source, COALESCE(SUM(days),0) FROM subs WHERE user_id=? GROUP BY source", (uid,)))
    invited = (await fetch("SELECT COUNT(*) FROM users WHERE referred_by=?", (uid,), one=True))[0]
    invited_paid = (await fetch(
        "SELECT COUNT(DISTINCT u.id) FROM users u JOIN payments p ON p.user_id=u.id AND p.status='paid' "
        "WHERE u.referred_by=?", (uid,), one=True,
    ))[0]
    return dict(
        uid=uid, username=uname, created=created, last_seen=last_seen or 0, until=until or 0, trial=trial,
        ref=ref, banned=banned, purchases=cnt, spent=spent, first=first, last=last, days=days,
        invited=invited, invited_paid=invited_paid,
    )


def report_text(s: dict) -> str:
    d = s["days"]
    sub = f"до {fmt(s['until'])} (осталось {left_str(s['until'])})" if s["until"] > now() else "нет"
    buys = f"🛒 Покупок: {s['purchases']} на {s['spent']} ₽"
    if s["purchases"]:
        buys += f" (первая {fmt(s['first'])}, последняя {fmt(s['last'])})"
    return (
        f"👤 <code>{s['uid']}</code> @{s['username'] or '—'}\n"
        f"📅 Регистрация: {fmt(s['created'])}\n"
        f"👀 Последний визит: {fmt(s['last_seen']) if s['last_seen'] else '—'}\n"
        f"⏳ Подписка: {sub}\n{buys}\n"
        f"📦 Дней выдано: куплено {d.get('payment', 0)}, пробный {d.get('trial', 0)}, "
        f"промо {d.get('promo', 0)}, бонусы {d.get('referral', 0)}, от админа {d.get('admin', 0)}, забрано {-d.get('admin_take', 0)}\n"
        f"👥 Приглашено: {s['invited']} (оплатили {s['invited_paid']}), пригласил: {s['ref'] or '—'}"
        + ("\n🚫 <b>Забанен</b>" if s["banned"] else "")
    )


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
        if u:
            await execute("UPDATE users SET last_seen=? WHERE id=?", (now(), u.id))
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
    until, key = await activate(uid, days, "payment", pid)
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
        await activate(ref, REF_BONUS_DAYS, "referral")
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
    b.button(text="➖ Забрать дни", callback_data="a:take")
    b.button(text="🏷 Промокоды", callback_data="a:promo")
    b.button(text="📢 Рассылка", callback_data="a:broadcast")
    b.button(text="📥 Экспорт CSV", callback_data="a:export")
    b.button(text="💾 Бэкап базы", callback_data="a:backup")
    b.button(text="👮 Админы", callback_data="a:admins")
    b.adjust(2, 2, 2, 2, 2)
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
    b.button(text="➕ Выдать дни", callback_data=f"a:giveto:{uid}")
    b.button(text="➖ Забрать дни", callback_data=f"a:takefrom:{uid}")
    b.button(text="🚫 Бан / разбан", callback_data=f"a:ban:{uid}")
    b.button(text="❌ Отозвать подписку", callback_data=f"a:rev:{uid}")
    b.button(text="✉️ Написать", callback_data=f"rep:{uid}")
    b.button(text="📜 История", callback_data=f"a:hist:{uid}")
    b.adjust(2, 2, 2)
    return b.as_markup()


NOT_CMD = ~F.text.startswith("/")


# ───────────── Пользовательская часть ─────────────
user = Router()


@user.message(CommandStart())
async def start(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    is_new = await ensure_user(uid, m.from_user.username)
    if is_new:
        await log_event(uid, "start", command.args or "")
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
    until, key = await activate(uid, TRIAL_DAYS, "trial")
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
    s = await user_stats(uid)
    if until > now():
        status = f"✅ Подписка до <b>{fmt(until)}</b> (осталось {left_str(until)})\n\n<code>{html.escape(key)}</code>"
    else:
        status = "❌ Подписки нет."
    await c.message.edit_text(
        f"👤 ID: <code>{uid}</code>\n{status}\n\n"
        f"📈 Покупок: {s['purchases']} на {s['spent']} ₽ · получено дней: {sum(v for v in s['days'].values() if v > 0)}\n"
        f"📅 С нами с {fmt(s['created'])}\n\n"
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
        until, _ = await activate(uid, value, "promo")
        await m.answer(f"🎉 Промокод активирован: +{value} дн. Подписка до {fmt(until)}", reply_markup=main_kb())
    else:
        await execute("UPDATE users SET discount=? WHERE id=?", (value, uid))
        await log_event(uid, "promo_discount", f"{code} {value}%")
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
def _is_admin(obj) -> bool:
    return bool(obj.from_user) and obj.from_user.id in ADMIN_IDS


admin.message.filter(_is_admin)
admin.callback_query.filter(_is_admin)


class Admin(StatesGroup):
    give = State()
    take = State()
    add_admin = State()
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
    t, day = now(), 86400
    midnight = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())

    async def one(sql, *args):
        return (await fetch(sql, args, one=True))[0]

    async def revenue(since):
        return await one("SELECT COALESCE(SUM(amount),0) FROM payments WHERE status='paid' AND paid_at>=?", since)

    total = await one("SELECT COUNT(*) FROM users")
    new_today = await one("SELECT COUNT(*) FROM users WHERE created>=?", midnight)
    new_week = await one("SELECT COUNT(*) FROM users WHERE created>=?", t - 7 * day)
    online = await one("SELECT COUNT(*) FROM users WHERE last_seen>=?", midnight)
    active = await one("SELECT COUNT(*) FROM users WHERE sub_until>?", t)
    expiring = await one("SELECT COUNT(*) FROM users WHERE sub_until>? AND sub_until<?", t, t + 3 * day)
    banned = await one("SELECT COUNT(*) FROM users WHERE banned=1")
    payers = await one("SELECT COUNT(DISTINCT user_id) FROM payments WHERE status='paid'")
    cnt_all = await one("SELECT COUNT(*) FROM payments WHERE status='paid'")
    r_today, r_week, r_month, r_all = (
        await revenue(midnight), await revenue(t - 7 * day), await revenue(t - 30 * day), await revenue(0)
    )
    by_method = await fetch(
        "SELECT method, COUNT(*), COALESCE(SUM(amount),0) FROM payments WHERE status='paid' GROUP BY method"
    )
    by_plan = await fetch(
        "SELECT plan, COUNT(*), COALESCE(SUM(amount),0) FROM payments WHERE status='paid' GROUP BY plan"
    )
    names = {"card": "💳 Карта", "crypto": "🪙 Крипта"}
    methods = "\n".join(f"{names.get(m, m)}: {n} шт. / {s} ₽" for m, n, s in by_method) or "платежей нет"
    plans = "\n".join(f"{PLANS.get(p, (p,))[0]}: {n} шт. / {s} ₽" for p, n, s in by_plan) or "—"
    avg = round(r_all / cnt_all) if cnt_all else 0
    conv = round(payers / total * 100, 1) if total else 0
    await c.message.edit_text(
        f"📊 <b>Статистика</b>\n"
        f"👥 Пользователей: {total} (+{new_today} сегодня, +{new_week} за 7 дн.)\n"
        f"👀 Заходили сегодня: {online}\n"
        f"✅ Активных подписок: {active} (истекают за 3 дня: {expiring})\n"
        f"🚫 Забанено: {banned}\n\n"
        f"💰 Выручка: сегодня {r_today} ₽ · 7 дн. {r_week} ₽ · 30 дн. {r_month} ₽ · всего {r_all} ₽\n"
        f"🧾 Оплат: {cnt_all}, средний чек {avg} ₽\n"
        f"🎯 Платящих: {payers} ({conv}% от всех)\n\n"
        f"<b>По способам</b>\n{methods}\n\n<b>По тарифам</b>\n{plans}",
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
    s = await user_stats(int(m.text))
    await state.clear()
    if not s:
        return await m.answer("Пользователь не найден.", reply_markup=admin_kb())
    await m.answer(report_text(s), reply_markup=user_card_kb(s["uid"]))


async def take_days(uid: int, days: int) -> int | None:
    """Забирает N дней подписки. None — подписки нет, 0 — подписка закончилась, иначе новый срок."""
    row = await fetch("SELECT sub_until, vpn_key FROM users WHERE id=?", (uid,), one=True)
    if not row or (row[0] or 0) <= now():
        return None
    new = row[0] - days * 86400
    real = min(days, -(-(row[0] - now()) // 86400))  # сколько дней реально снято
    if new <= now():
        new = 0
        await disable_vpn_key(uid)
    else:
        await provision_vpn(uid, new, row[1])
    await execute("UPDATE users SET sub_until=?, notified=0 WHERE id=?", (new, uid))
    await insert(
        "INSERT INTO subs(user_id, source, days, started, until, payment_id, created) VALUES(?,?,?,?,?,?,?)",
        (uid, "admin_take", -real, now(), new, None, now()),
    )
    await log_event(uid, "taken", f"-{real} дн.")
    return new


async def ask_days(c: CallbackQuery, state: FSMContext, mode: str, uid: int | None):
    await state.clear()
    await state.set_state(Admin.give if mode == "give" else Admin.take)
    verb = "выдать" if mode == "give" else "забрать"
    if uid:
        await state.update_data(uid=uid)
        text = f"Сколько дней {verb} пользователю <code>{uid}</code>? Отправь число."
    else:
        text = f"Отправь: <code>user_id дней</code> ({verb})\nНапример: <code>123456789 30</code>"
    await c.message.answer(text + "\n(отмена — /admin)")
    await c.answer()


@admin.callback_query(F.data == "a:give")
async def give_start(c: CallbackQuery, state: FSMContext):
    await ask_days(c, state, "give", None)


@admin.callback_query(F.data == "a:take")
async def take_start(c: CallbackQuery, state: FSMContext):
    await ask_days(c, state, "take", None)


@admin.callback_query(F.data.startswith("a:giveto:"))
async def give_card(c: CallbackQuery, state: FSMContext):
    await ask_days(c, state, "give", int(c.data.split(":")[2]))


@admin.callback_query(F.data.startswith("a:takefrom:"))
async def take_card(c: CallbackQuery, state: FSMContext):
    await ask_days(c, state, "take", int(c.data.split(":")[2]))


async def parse_uid_days(m: Message, state: FSMContext):
    """Принимает 'id дней' или просто 'дней', если пользователь уже выбран в карточке."""
    data = await state.get_data()
    parts = m.text.split()
    try:
        uid, days = (data["uid"], int(parts[0])) if data.get("uid") else (int(parts[0]), int(parts[1]))
        assert 0 < days <= 3650
    except (ValueError, IndexError, AssertionError):
        await m.answer("Неверный формат. Пример: <code>123456789 30</code> (дней от 1 до 3650)")
        return None
    return uid, days


@admin.message(Admin.give, F.text, NOT_CMD)
async def give_do(m: Message, state: FSMContext, bot: Bot):
    parsed = await parse_uid_days(m, state)
    if not parsed:
        return
    uid, days = parsed
    await state.clear()
    until, _ = await activate(uid, days, "admin")
    await m.answer(
        f"✅ Пользователю {uid} выдано {days} дн.\nПодписка до {fmt(until)} (осталось {left_str(until)})",
        reply_markup=admin_kb(),
    )
    await safe_send(bot, uid, f"🎁 Тебе выдана подписка до {fmt(until)}", main_kb())


@admin.message(Admin.take, F.text, NOT_CMD)
async def take_do(m: Message, state: FSMContext, bot: Bot):
    parsed = await parse_uid_days(m, state)
    if not parsed:
        return
    uid, days = parsed
    await state.clear()
    res = await take_days(uid, days)
    if res is None:
        return await m.answer(f"У пользователя {uid} нет активной подписки (или он не найден).", reply_markup=admin_kb())
    if res == 0:
        await m.answer(f"✅ У {uid} забрано {days} дн. — подписка закончилась.", reply_markup=admin_kb())
        await safe_send(bot, uid, "ℹ️ Администратор уменьшил срок подписки, она закончилась.", main_kb())
    else:
        await m.answer(
            f"✅ У {uid} забрано {days} дн.\nПодписка до {fmt(res)} (осталось {left_str(res)})", reply_markup=admin_kb()
        )
        await safe_send(bot, uid, f"ℹ️ Администратор уменьшил срок подписки. Теперь она до {fmt(res)}.", main_kb())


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
def make_csv(header, rows, name, ts_cols=()):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow([fmt(v) if i in ts_cols and v else v for i, v in enumerate(r)])
    return BufferedInputFile(buf.getvalue().encode("utf-8-sig"), name)


async def export(c: CallbackQuery):
    users = await fetch(
        "SELECT u.id, u.username, u.created, u.last_seen, u.sub_until, u.trial_used, u.referred_by, u.banned, "
        "(SELECT COUNT(*) FROM payments p WHERE p.user_id=u.id AND p.status='paid'), "
        "(SELECT COALESCE(SUM(amount),0) FROM payments p WHERE p.user_id=u.id AND p.status='paid') FROM users u"
    )
    pays = await fetch("SELECT id, user_id, plan, amount, method, status, created, paid_at FROM payments")
    subs = await fetch("SELECT id, user_id, source, days, started, until, payment_id, created FROM subs")
    await c.message.answer_document(make_csv(
        ["id", "username", "registered", "last_seen", "sub_until", "trial_used", "referred_by", "banned",
         "purchases", "spent_rub"], users, "users.csv", ts_cols=(2, 3, 4)))
    await c.message.answer_document(make_csv(
        ["id", "user_id", "plan", "amount_rub", "method", "status", "created", "paid_at"],
        pays, "payments.csv", ts_cols=(6, 7)))
    await c.message.answer_document(make_csv(
        ["id", "user_id", "source", "days", "started", "until", "payment_id", "created"],
        subs, "subscriptions.csv", ts_cols=(4, 5, 7)))
    await c.answer()


@admin.callback_query(F.data.startswith("a:ban:"))
async def ban_toggle(c: CallbackQuery):
    uid = int(c.data.split(":")[2])
    await execute("UPDATE users SET banned=1-banned WHERE id=?", (uid,))
    banned = (await fetch("SELECT banned FROM users WHERE id=?", (uid,), one=True))[0]
    await log_event(uid, "ban" if banned else "unban")
    await c.answer("🚫 Забанен" if banned else "✅ Разбанен", show_alert=True)


@admin.callback_query(F.data.startswith("a:rev:"))
async def revoke(c: CallbackQuery):
    uid = int(c.data.split(":")[2])
    await disable_vpn_key(uid)
    await execute("UPDATE users SET sub_until=0 WHERE id=?", (uid,))
    await log_event(uid, "revoked", f"by {c.from_user.id}")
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


async def owner_only(c: CallbackQuery) -> bool:
    if c.from_user.id not in OWNER_IDS:
        await c.answer("Только для владельца бота", show_alert=True)
        return False
    return True


async def admins_panel():
    rows = await fetch(
        "SELECT a.user_id, u.username, a.created FROM admins a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.created"
    )
    lines = [f"👑 <code>{o}</code> — владелец" for o in sorted(OWNER_IDS)]
    lines += [f"👮 <code>{uid}</code> @{uname or '—'} · с {fmt(cr)}" for uid, uname, cr in rows]
    b = InlineKeyboardBuilder()
    b.button(text="➕ Добавить админа", callback_data="a:addadm")
    for uid, uname, _ in rows:
        b.button(text=f"🗑 Убрать {'@' + uname if uname else uid}", callback_data=f"a:rmadm:{uid}")
    b.button(text="⬅️ В админку", callback_data="a:home")
    b.adjust(1)
    return "👮 <b>Администраторы</b>\n" + "\n".join(lines), b.as_markup()


@admin.callback_query(F.data == "a:home")
async def admin_home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("🛠 <b>Админ-панель</b>", reply_markup=admin_kb())


@admin.callback_query(F.data == "a:admins")
async def admins_menu(c: CallbackQuery):
    if not await owner_only(c):
        return
    text, kb = await admins_panel()
    await c.message.edit_text(text, reply_markup=kb)


@admin.callback_query(F.data == "a:addadm")
async def add_admin_start(c: CallbackQuery, state: FSMContext):
    if not await owner_only(c):
        return
    await state.clear()
    await state.set_state(Admin.add_admin)
    await c.message.answer(
        "Отправь ID нового админа (число) или @username, если он уже писал боту.\n"
        "ID можно узнать у @userinfobot. (отмена — /admin)"
    )
    await c.answer()


@admin.message(Admin.add_admin, F.text, NOT_CMD)
async def add_admin_do(m: Message, state: FSMContext, bot: Bot):
    if m.from_user.id not in OWNER_IDS:
        return
    t = m.text.strip()
    if t.startswith("@"):
        row = await fetch("SELECT id FROM users WHERE LOWER(username)=LOWER(?)", (t[1:],), one=True)
        if not row:
            return await m.answer("Не нашёл такого пользователя. Пусть сначала напишет боту /start, или отправь его ID.")
        uid = row[0]
    elif t.isdigit():
        uid = int(t)
    else:
        return await m.answer("Нужен числовой ID или @username.")
    if uid in OWNER_IDS:
        return await m.answer("Он уже владелец.")
    if uid in ADMIN_IDS:
        return await m.answer("Он уже админ.")
    await state.clear()
    await execute("INSERT OR IGNORE INTO admins(user_id, added_by, created) VALUES(?,?,?)", (uid, m.from_user.id, now()))
    ADMIN_IDS.add(uid)
    await log_event(uid, "admin_added", f"by {m.from_user.id}")
    sent = await safe_send(bot, uid, "👮 Тебя назначили администратором бота. Открой панель командой /admin")
    text, kb = await admins_panel()
    note = "" if sent else "\n⚠️ Не удалось написать ему: пусть откроет бота и нажмёт /start."
    await m.answer(f"✅ Админ <code>{uid}</code> добавлен.{note}\n\n{text}", reply_markup=kb)


@admin.callback_query(F.data.startswith("a:rmadm:"))
async def rm_admin(c: CallbackQuery):
    if not await owner_only(c):
        return
    uid = int(c.data.split(":")[2])
    await execute("DELETE FROM admins WHERE user_id=?", (uid,))
    if uid not in OWNER_IDS:
        ADMIN_IDS.discard(uid)
    await log_event(uid, "admin_removed", f"by {c.from_user.id}")
    await safe_send(c.bot, uid, "ℹ️ Ты больше не администратор бота.")
    text, kb = await admins_panel()
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer("Админ убран")


@admin.callback_query(F.data.startswith("a:hist:"))
async def user_hist(c: CallbackQuery):
    uid = int(c.data.split(":")[2])
    src_names = {"payment": "💳 покупка", "trial": "🎁 пробный", "promo": "🏷 промо",
                 "referral": "👥 бонус", "admin": "🛠 админ", "admin_take": "➖ забрал админ"}
    subs = await fetch(
        "SELECT source, days, until, created FROM subs WHERE user_id=? ORDER BY id DESC LIMIT 10", (uid,)
    )
    events = await fetch("SELECT kind, info, created FROM events WHERE user_id=? ORDER BY id DESC LIMIT 10", (uid,))
    l1 = [f"{fmt(cr)} · {src_names.get(s, s)} · {d:+d} дн. → до {fmt(u) if u else 'нет'}" for s, d, u, cr in subs]
    l2 = [f"{fmt(cr)} · {k} {i}".strip() for k, i, cr in events]
    await c.message.answer(
        f"📜 <b>История {uid}</b>\n" + ("\n".join(l1) or "выдач нет")
        + "\n\n<b>События</b>\n" + ("\n".join(l2) or "—")
    )
    await c.answer()


def _backup_file() -> str:
    dst = "backup.db"
    src, out = sqlite3.connect(DB), sqlite3.connect(dst)
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    return dst


@admin.callback_query(F.data == "a:backup")
async def backup(c: CallbackQuery):
    if not await owner_only(c):
        return
    path = await asyncio.to_thread(_backup_file)
    await c.message.answer_document(
        FSInputFile(path, filename=f"vpn_backup_{datetime.now():%Y%m%d_%H%M}.db"),
        caption="💾 Бэкап базы. Чтобы восстановить: отправь этот файл боту с подписью /restore",
    )
    await c.answer()


@admin.message(F.document, F.caption.startswith("/restore"))
async def restore(m: Message, bot: Bot):
    if m.from_user.id not in OWNER_IDS:
        return await m.answer("Восстанавливать базу может только владелец.")
    tmp = "restore.db"
    await bot.download(m.document, destination=tmp)

    def _restore():
        src = sqlite3.connect(tmp)
        try:
            src.execute("SELECT COUNT(*) FROM users")  # проверка, что это наша база
            dst = sqlite3.connect(DB)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()

    try:
        await asyncio.to_thread(_restore)
        await db_init()  # применить миграции, если база от старой версии
        await load_admins()
        await m.answer("✅ База восстановлена")
    except Exception as e:
        await m.answer(f"❌ Не удалось восстановить: {html.escape(str(e))}")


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
                await log_event(uid, "expired")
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


async def backup_loop(bot: Bot):
    await asyncio.sleep(3600)
    while True:
        try:
            path = await asyncio.to_thread(_backup_file)
            for admin_id in OWNER_IDS:
                try:
                    await bot.send_document(
                        admin_id,
                        FSInputFile(path, filename=f"vpn_backup_{datetime.now():%Y%m%d}.db"),
                        caption="💾 Ежедневный бэкап базы (восстановление: отправь файл с подписью /restore)",
                    )
                except Exception:
                    pass
        except Exception:
            log.exception("backup")
        await asyncio.sleep(86400)


async def main():
    logging.basicConfig(level=logging.INFO)
    await db_init()
    await load_admins()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher(storage=MemoryStorage())
    dp.update.outer_middleware(BanMiddleware())
    dp.include_routers(admin, user)
    asyncio.create_task(crypto_loop(bot))
    asyncio.create_task(maintenance_loop(bot))
    asyncio.create_task(backup_loop(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
