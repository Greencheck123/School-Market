from __future__ import annotations

import asyncio
import html
import logging
import os
import re
from pathlib import Path
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)
from dotenv import load_dotenv

from wallet_ledger import WalletError, WalletLedger, from_atomic, to_atomic

load_dotenv(dotenv_path=Path(__file__).resolve().with_name(".env"), override=True)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DATABASE_PATH = os.getenv("DATABASE_PATH", "schoolmarket.db")
WEBAPP_URL = (os.getenv("WEBAPP_URL") or "https://greencheck123.github.io/School-Market").strip().rstrip("/")
ADMIN_IDS = {
    int(value)
    for value in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",")
    if value.isdigit()
}
MODERATOR_IDS = {
    int(value)
    for value in os.getenv("MODERATOR_IDS", "").replace(" ", "").split(",")
    if value.isdigit()
} | ADMIN_IDS

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("schoolmarket")

router = Router()
db = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA foreign_keys=ON")


def execute(sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
    cursor = db.execute(sql, params)
    db.commit()
    return cursor


def one(sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
    return db.execute(sql, params).fetchone()


def all_rows(sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    return db.execute(sql, params).fetchall()


def now() -> int:
    return int(time.time())


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def rubles(value: int) -> str:
    return f"{int(value):,}".replace(",", " ") + " ₽"


def crypto_money(asset: str, amount_atomic: int) -> str:
    return f"{from_atomic(asset, int(amount_atomic))} {asset.upper()}"


def user_name(user_id: int) -> str:
    row = one("SELECT username, full_name FROM users WHERE user_id=?", (user_id,))
    if row and row["username"]:
        return "@" + esc(row["username"])
    label = row["full_name"] if row and row["full_name"] else f"ID {user_id}"
    return f'<a href="tg://user?id={user_id}">{esc(label)}</a>'


def save_user(user: Any) -> None:
    if user is None:
        return
    execute(
        """
        INSERT INTO users(user_id, username, full_name, created_at)
        VALUES(?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username,
            full_name=excluded.full_name
        """,
        (user.id, user.username, user.full_name or "", now()),
    )


def is_moderator(user_id: int) -> bool:
    return user_id in MODERATOR_IDS


def init_db() -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS listings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL CHECK(kind IN ('service', 'task')),
            author_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            price_rub INTEGER NOT NULL,
            deadline TEXT NOT NULL DEFAULT 'Не указан',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            reviewed_by INTEGER,
            review_note TEXT
        );
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            listing_id INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('service', 'task')),
            buyer_id INTEGER NOT NULL,
            seller_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'in_progress',
            payment_status TEXT NOT NULL DEFAULT 'not_connected',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS order_moderators (
            order_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            joined_at INTEGER NOT NULL,
            PRIMARY KEY(order_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS order_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            sender_id INTEGER NOT NULL,
            source_chat_id INTEGER NOT NULL,
            source_message_id INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS hidden_orders (
            order_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            hidden_at INTEGER NOT NULL,
            PRIMARY KEY(order_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS bans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            set_by INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            until_ts INTEGER,
            active INTEGER NOT NULL DEFAULT 1,
            notice_chat_id INTEGER,
            notice_message_id INTEGER
        );
        CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reporter_id INTEGER NOT NULL,
            listing_id INTEGER,
            order_id INTEGER,
            reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS moderation_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            moderator_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            target_type TEXT NOT NULL,
            target_id INTEGER NOT NULL,
            details TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL
        );
        """
    )
    db.commit()

    listing_columns = {row["name"] for row in db.execute("PRAGMA table_info(listings)").fetchall()}
    if "asset" not in listing_columns:
        db.execute("ALTER TABLE listings ADD COLUMN asset TEXT NOT NULL DEFAULT 'TON'")
    if "amount_atomic" not in listing_columns:
        db.execute("ALTER TABLE listings ADD COLUMN amount_atomic INTEGER NOT NULL DEFAULT 0")
    db.execute(
        "UPDATE listings SET status='needs_reprice' "
        "WHERE amount_atomic=0 AND price_rub>0 AND status IN ('approved','pending')"
    )
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS app_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            sender_id INTEGER NOT NULL,
            body TEXT NOT NULL DEFAULT '',
            message_type TEXT NOT NULL DEFAULT 'text',
            source TEXT NOT NULL DEFAULT 'telegram',
            created_at INTEGER NOT NULL DEFAULT (unixepoch())
        );
        CREATE INDEX IF NOT EXISTS idx_app_messages_order ON app_messages(order_id, id);
        """
    )
    WalletLedger(db).init_schema()
    db.commit()


class ListingForm(StatesGroup):
    title = State()
    description = State()
    price = State()
    deadline = State()


class ReportForm(StatesGroup):
    reason = State()


class BanForm(StatesGroup):
    duration = State()
    reason = State()


class OrderChat(StatesGroup):
    active = State()


class WithdrawalForm(StatesGroup):
    amount = State()
    destination = State()


def btn(label: str, data: str, style: str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=data, style=style)


def main_keyboard(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [btn("🛒 Магазин услуг", "menu:store", "primary")],
        [btn("📋 Биржа заданий", "menu:tasks", "success")],
        [btn("📦 Мои заказы", "orders:mine", "primary"), btn("🗂 Мои объявления", "my:listings", "success")],
        [btn("💎 Кошелёк", "wallet:home", "primary")],
        [btn("👤 Профиль", "profile")],
    ]
    if WEBAPP_URL.startswith("https://"):
        rows.insert(4, [InlineKeyboardButton(
            text="🌐 Открыть SchoolMarket",
            web_app=WebAppInfo(url=WEBAPP_URL),
            style="success",
        )])
    if is_moderator(user_id):
        rows.append([btn("🛡 Панель модератора", "mod:home", "primary")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def store_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("🛍 Заказать услугу", "browse:service:0", "success")],
        [btn("➕ Создать услугу", "create:service", "primary")],
        [btn("⬅️ Главное меню", "menu:home")],
    ])


def tasks_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("📝 Опубликовать задание", "create:task", "success")],
        [btn("🔎 Найти задание", "browse:task:0", "primary")],
        [btn("⬅️ Главное меню", "menu:home")],
    ])


def moderator_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("⏳ Объявления на проверке", "mod:queue")],
        [btn("🚩 Жалобы", "mod:reports", "danger"), btn("⛔ Активные баны", "mod:bans", "danger")],
        [btn("📦 Последние заказы", "mod:orders", "primary")],
        [btn("📤 Заявки на вывод (DEMO)", "mod:withdrawals", "primary")],
        [btn("⬅️ Главное меню", "menu:home")],
    ])


def audit(moderator_id: int, action: str, target_type: str, target_id: int, details: str = "") -> None:
    execute(
        "INSERT INTO moderation_log(moderator_id, action, target_type, target_id, details, created_at) VALUES(?,?,?,?,?,?)",
        (moderator_id, action, target_type, target_id, details, now()),
    )


def get_ban(user_id: int) -> sqlite3.Row | None:
    row = one("SELECT * FROM bans WHERE user_id=? AND active=1 ORDER BY id DESC LIMIT 1", (user_id,))
    if row and row["until_ts"] is not None and row["until_ts"] <= now():
        execute("UPDATE bans SET active=0 WHERE id=?", (row["id"],))
        return None
    return row


def remaining(seconds: int) -> str:
    seconds = max(0, seconds)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if days:
        return f"{days} дн. {hours} ч. {minutes} мин."
    if hours:
        return f"{hours} ч. {minutes} мин. {seconds} сек."
    if minutes:
        return f"{minutes} мин. {seconds} сек."
    return f"{seconds} сек."


def ban_message(row: sqlite3.Row) -> str:
    if row["until_ts"] is None:
        expiry = "<b>Срок:</b> навсегда"
        countdown = "Блокировка не имеет срока окончания."
    else:
        end = datetime.fromtimestamp(row["until_ts"], timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
        expiry = f"<b>Окончание:</b> {end}"
        countdown = f"<b>Осталось:</b> {remaining(row['until_ts'] - now())}"
    return (
        "⛔ <b>Доступ к SchoolMarket ограничен</b>\n\n"
        f"<b>Причина:</b> {esc(row['reason'])}\n"
        f"<b>Выдал:</b> {user_name(row['set_by'])}\n"
        f"{expiry}\n{countdown}\n"
        f"<b>Номер блокировки:</b> #{row['id']}\n\n"
        "Пока блокировка действует, команды, кнопки и сообщения недоступны."
    )


async def show_ban(bot: Bot, row: sqlite3.Row) -> None:
    text = ban_message(row)
    if row["notice_message_id"]:
        try:
            await bot.edit_message_text(
                chat_id=row["notice_chat_id"] or row["user_id"],
                message_id=row["notice_message_id"],
                text=text,
                reply_markup=None,
            )
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
        except TelegramForbiddenError:
            return
    try:
        sent = await bot.send_message(row["user_id"], text)
        execute(
            "UPDATE bans SET notice_chat_id=?, notice_message_id=? WHERE id=?",
            (sent.chat.id, sent.message_id, row["id"]),
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        logger.info("Cannot send ban notification to user %s", row["user_id"])


class BanMiddleware(BaseMiddleware):
    def __init__(self, bot: Bot):
        self.bot = bot

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user:
            save_user(user)
            ban = get_ban(user.id)
            if ban:
                if isinstance(event, CallbackQuery):
                    try:
                        await event.answer("Вы заблокированы. Подробности — в сообщении от бота.", show_alert=True)
                    except TelegramBadRequest:
                        pass
                await show_ban(self.bot, ban)
                return None
        return await handler(event, data)


def set_ban(user_id: int, moderator_id: int, reason: str, until_ts: int | None) -> None:
    execute("UPDATE bans SET active=0 WHERE user_id=? AND active=1", (user_id,))
    execute(
        "INSERT INTO bans(user_id, set_by, reason, created_at, until_ts, active) VALUES(?,?,?,?,?,1)",
        (user_id, moderator_id, reason, now(), until_ts),
    )


async def ban_worker(bot: Bot) -> None:
    while True:
        try:
            rows = all_rows("SELECT * FROM bans WHERE active=1")
            for row in rows:
                if row["until_ts"] is not None and row["until_ts"] <= now():
                    execute("UPDATE bans SET active=0 WHERE id=?", (row["id"],))
                    if row["notice_chat_id"] and row["notice_message_id"]:
                        try:
                            await bot.edit_message_text(
                                chat_id=row["notice_chat_id"],
                                message_id=row["notice_message_id"],
                                text="✅ <b>Срок блокировки завершён.</b> Доступ к SchoolMarket восстановлен.",
                            )
                        except TelegramBadRequest:
                            pass
                    try:
                        await bot.send_message(row["user_id"], "✅ Ваша блокировка завершилась. Доступ к SchoolMarket восстановлен.")
                    except (TelegramBadRequest, TelegramForbiddenError):
                        pass
                elif row["notice_message_id"]:
                    await show_ban(bot, row)
        except Exception:
            logger.exception("Ban worker failed")
        await asyncio.sleep(30)


async def safe_edit(callback: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    if not callback.message:
        return
    try:
        await callback.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest:
        await callback.message.answer(text, reply_markup=markup)


def listing_text(listing: sqlite3.Row) -> str:
    kind = "Услуга" if listing["kind"] == "service" else "Задание"
    return (
        f"{'🛍' if listing['kind'] == 'service' else '📋'} <b>{esc(listing['title'])}</b>\n\n"
        f"<b>Цена:</b> {crypto_money(listing['asset'], listing['amount_atomic']) if listing['amount_atomic'] else 'Не указана'}\n"
        f"<b>Автор:</b> {user_name(listing['author_id'])}\n"
        f"<b>Тип:</b> {kind}\n"
        f"<b>Срок:</b> {esc(listing['deadline'])}\n\n"
        f"<b>Описание:</b>\n{esc(listing['description'])}\n\n"
        "⚠️ Внутренний кошелёк сейчас работает только в демонстрационном режиме. Реальные криптопереводы отключены."
    )


def listing_keyboard(listing: sqlite3.Row, viewer_id: int) -> InlineKeyboardMarkup:
    rows = []
    if listing["author_id"] != viewer_id:
        label = "🛒 Заказать услугу" if listing["kind"] == "service" else "🙋 Откликнуться на задание"
        rows.append([btn(label, f"listing:take:{listing['id']}", "success")])
    rows.extend([
        [btn("🚩 Пожаловаться", f"listing:report:{listing['id']}", "danger")],
        [btn("⬅️ Назад", f"browse:{listing['kind']}:0")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def order_keyboard(order: sqlite3.Row, user_id: int) -> InlineKeyboardMarkup:
    rows = [[btn("💬 Открыть чат заказа", f"order:chat:{order['id']}", "primary")]]
    if user_id == order["buyer_id"] and order["status"] == "in_progress" and order["payment_status"] != "demo_escrow":
        rows.append([btn("💸 Оплатить из кошелька (DEMO)", f"order:pay_demo:{order['id']}", "success")])
    if user_id == order["seller_id"] and order["status"] == "in_progress":
        rows.append([btn("✅ Отправить на подтверждение", f"order:ready:{order['id']}", "success")])
    if user_id == order["buyer_id"] and order["status"] == "awaiting_review":
        rows.append([btn("✅ Подтвердить выполнение", f"order:complete:{order['id']}", "success")])
    if user_id in (order["buyer_id"], order["seller_id"]) and order["status"] in ("in_progress", "awaiting_review"):
        rows.append([btn("✖️ Отменить заказ", f"order:cancel:{order['id']}", "danger")])
    if user_id in (order["buyer_id"], order["seller_id"]) and order["status"] in ("in_progress", "awaiting_review"):
        rows.append([btn("⚖️ Сообщить о проблеме", f"order:report:{order['id']}", "danger")])
    if user_id in (order["buyer_id"], order["seller_id"]) and order["status"] in ("completed", "cancelled"):
        rows.append([btn("🗑 Убрать из моих заказов", f"order:hide:{order['id']}", "danger")])
    if is_moderator(user_id):
        joined = one("SELECT 1 FROM order_moderators WHERE order_id=? AND user_id=?", (order["id"], user_id))
        if not joined:
            rows.append([btn("🛡 Подключиться как модератор", f"order:join:{order['id']}")])
    if WEBAPP_URL and user_id in (order["buyer_id"], order["seller_id"]):
        listing = one("SELECT title FROM listings WHERE id=?", (order["listing_id"],))
        if listing and WEBAPP_URL.startswith("https://"):
            query = urlencode({"order_id": order["id"], "item": listing["title"]})
            rows.append([InlineKeyboardButton(
                text="🔗 Подключить Tonkeeper (тест)",
                web_app=WebAppInfo(url=f"{WEBAPP_URL}/?{query}"),
                style="primary",
            )])
    rows.append([btn("⬅️ Мои заказы", "orders:mine")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def order_text(order: sqlite3.Row) -> str:
    labels = {
        "in_progress": "В работе",
        "awaiting_review": "Ожидает подтверждения",
        "completed": "Завершён",
        "disputed": "Спор",
        "cancelled": "Отменён",
    }
    return (
        f"📦 <b>Заказ #{order['id']}</b>\n\n"
        f"<b>Статус:</b> {labels.get(order['status'], order['status'])}\n"
        f"<b>Покупатель:</b> {user_name(order['buyer_id'])}\n"
        f"<b>Исполнитель:</b> {user_name(order['seller_id'])}\n"
        f"<b>Объявление:</b> #{order['listing_id']}\n\n"
        f"Оплата: {'тестовый баланс зарезервирован' if order['payment_status'] == 'demo_escrow' else 'не произведена'}.\n"
        "Внутренние балансы сейчас демонстрационные: реальные криптоактивы не принимаются и не переводятся."
    )


async def notify_mods(bot: Bot, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    for moderator_id in MODERATOR_IDS:
        try:
            await bot.send_message(moderator_id, text, reply_markup=markup)
        except (TelegramBadRequest, TelegramForbiddenError):
            logger.info("Moderator %s has not started the bot", moderator_id)


async def show_catalog(callback: CallbackQuery, kind: str, page: int) -> None:
    rows = all_rows(
        "SELECT * FROM listings WHERE kind=? AND status='approved' AND amount_atomic > 0 ORDER BY id DESC LIMIT 8 OFFSET ?",
        (kind, page * 8),
    )
    title = "🛍 <b>Магазин услуг</b>" if kind == "service" else "📋 <b>Биржа заданий</b>"
    text = title + ("\n\nВыбери объявление:" if rows else "\n\nПока нет опубликованных объявлений.")
    buttons = []
    for row in rows:
        title_short = row["title"] if len(row["title"]) <= 30 else row["title"][:27] + "..."
        buttons.append([btn(f"{title_short} · {crypto_money(row['asset'], row['amount_atomic'])}", f"listing:open:{row['id']}")])
    nav = []
    if page > 0:
        nav.append(btn("⬅️ Назад", f"browse:{kind}:{page - 1}"))
    if len(rows) == 8:
        nav.append(btn("Далее ➡️", f"browse:{kind}:{page + 1}"))
    if nav:
        buttons.append(nav)
    buttons.append([btn("⬅️ В раздел", "menu:store" if kind == "service" else "menu:tasks")])
    await safe_edit(callback, text, InlineKeyboardMarkup(inline_keyboard=buttons))


async def create_order(callback: CallbackQuery, listing_id: int) -> None:
    listing = one("SELECT * FROM listings WHERE id=?", (listing_id,))
    if not listing or listing["status"] != "approved":
        await callback.answer("Объявление больше недоступно.", show_alert=True)
        return
    uid = callback.from_user.id
    if listing["author_id"] == uid:
        await callback.answer("Нельзя заказать собственное объявление.", show_alert=True)
        return

    if listing["kind"] == "service":
        buyer_id, seller_id = uid, listing["author_id"]
    else:
        buyer_id, seller_id = listing["author_id"], uid
        updated = execute(
            "UPDATE listings SET status='in_progress' WHERE id=? AND status='approved'",
            (listing_id,),
        )
        if updated.rowcount != 1:
            await callback.answer("Это задание уже взял другой исполнитель.", show_alert=True)
            return

    cursor = execute(
        """
        INSERT INTO orders(listing_id, kind, buyer_id, seller_id, status, payment_status, created_at, updated_at)
        VALUES(?, ?, ?, ?, 'in_progress', 'not_connected', ?, ?)
        """,
        (listing_id, listing["kind"], buyer_id, seller_id, now(), now()),
    )
    order_id = cursor.lastrowid
    order = one("SELECT * FROM orders WHERE id=?", (order_id,))
    await callback.message.answer(
        f"✅ <b>Создан тестовый заказ #{order_id}</b>\n\n"
        "Открой чат, чтобы согласовать детали. Реальная оплата не подключена — не отправляй деньги через этот бот.",
        reply_markup=order_keyboard(order, uid),
    )
    other_id = seller_id if uid == buyer_id else buyer_id
    try:
        await callback.bot.send_message(
            other_id,
            f"📦 Новый запрос по объявлению «{esc(listing['title'])}». Заказ #{order_id}.",
            reply_markup=order_keyboard(order, other_id),
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        pass
    await callback.answer("Заказ создан.")


def report_keyboard(report_id: int, order_id: int | None) -> InlineKeyboardMarkup:
    rows = []
    if order_id:
        rows.append([btn("Открыть заказ / подключиться", f"order:join:{order_id}")])
    rows.append([btn("Закрыть жалобу", f"mod:close-report:{report_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "👋 <b>Добро пожаловать в SchoolMarket!</b>\n\n"
        "Выбирай услугу, создавай своё предложение или публикуй задание для исполнителей.\n\n"
        "Выбери раздел:",
        reply_markup=main_keyboard(message.from_user.id),
    )


@router.message(Command("myid"))
async def my_id(message: Message) -> None:
    await message.answer(f"Твой Telegram ID: <code>{message.from_user.id}</code>")


@router.message(Command("help"))
async def help_command(message: Message) -> None:
    await message.answer(
        "<b>Команды</b>\n"
        "/start — главное меню\n/myid — мой ID\n/help — помощь\n"
        "/stopchat — выйти из чата заказа\n/admin — панель модератора\n"
        "/ban ID 7d причина — бан (модератор)\n/unban ID — снять бан\n\n"
        "Сроки: 30m, 12h, 7d или forever. Все заказы в этой версии тестовые."
    )


@router.message(Command("stopchat"))
async def stop_chat(message: Message, state: FSMContext) -> None:
    if await state.get_state() == OrderChat.active.state:
        await state.clear()
        await message.answer("Ты вышел из чата заказа. Вернуться можно из раздела «Мои заказы».", reply_markup=main_keyboard(message.from_user.id))
    else:
        await message.answer("Сейчас ты не находишься в чате заказа.")


def parse_duration(value: str) -> tuple[bool, int | None]:
    raw = value.strip().lower()
    if raw in {"forever", "permanent", "perm", "навсегда"}:
        return True, None
    match = re.fullmatch(r"(\d{1,5})(m|h|d)", raw)
    if not match:
        return False, None
    amount = int(match.group(1))
    if amount <= 0:
        return False, None
    seconds = amount * {"m": 60, "h": 3600, "d": 86400}[match.group(2)]
    if seconds > 3650 * 86400:
        return False, None
    return True, now() + seconds


async def notify_banned(bot: Bot, user_id: int) -> None:
    row = get_ban(user_id)
    if row:
        await show_ban(bot, row)


@router.message(Command("admin"))
async def admin_command(message: Message) -> None:
    if not is_moderator(message.from_user.id):
        await message.answer("У тебя нет прав модератора.")
        return
    await message.answer("🛡 <b>Панель модератора</b>", reply_markup=moderator_keyboard())


@router.message(Command("ban"))
async def ban_command(message: Message, bot: Bot) -> None:
    if not is_moderator(message.from_user.id):
        await message.answer("У тебя нет прав модератора.")
        return
    parts = (message.text or "").split(maxsplit=3)
    if len(parts) != 4 or not parts[1].isdigit():
        await message.answer("Формат: /ban ID 7d причина\nПример: /ban 123456789 12h Спам")
        return
    target_id = int(parts[1])
    if target_id in ADMIN_IDS:
        await message.answer("Нельзя заблокировать главного администратора.")
        return
    valid, until_ts = parse_duration(parts[2])
    if not valid:
        await message.answer("Неверный срок. Примеры: 30m, 12h, 7d, forever.")
        return
    reason = parts[3].strip()
    set_ban(target_id, message.from_user.id, reason, until_ts)
    audit(message.from_user.id, "ban", "user", target_id, reason)
    await message.answer(f"Пользователь {target_id} заблокирован.")
    await notify_banned(bot, target_id)


@router.message(Command("unban"))
async def unban_command(message: Message, bot: Bot) -> None:
    if not is_moderator(message.from_user.id):
        await message.answer("У тебя нет прав модератора.")
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /unban ID")
        return
    target_id = int(parts[1])
    execute("UPDATE bans SET active=0 WHERE user_id=? AND active=1", (target_id,))
    audit(message.from_user.id, "unban", "user", target_id)
    await message.answer(f"Блокировки пользователя {target_id} сняты.")
    try:
        await bot.send_message(target_id, "✅ Блокировка снята. Доступ к SchoolMarket восстановлен.")
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


@router.callback_query(F.data == "menu:open_app")
async def open_mini_app(callback: CallbackQuery) -> None:
    if not WEBAPP_URL.startswith("https://"):
        await callback.answer("Mini App URL не настроен.", show_alert=True)
        return
    await callback.answer()
    await callback.message.answer(
        "🌐 <b>SchoolMarket Mini App</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Открыть полное приложение", web_app=WebAppInfo(url=WEBAPP_URL), style="primary")
        ]]),
    )


@router.callback_query(F.data == "menu:home")
async def home(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer()
    await safe_edit(callback, "Главное меню SchoolMarket:", main_keyboard(callback.from_user.id))


@router.callback_query(F.data == "menu:store")
async def store(callback: CallbackQuery) -> None:
    await callback.answer()
    await safe_edit(callback, "🛒 <b>Магазин услуг</b>\n\nЗакажи услугу или создай собственное предложение.", store_keyboard())


@router.callback_query(F.data == "menu:tasks")
async def tasks(callback: CallbackQuery) -> None:
    await callback.answer()
    await safe_edit(callback, "📋 <b>Биржа заданий</b>\n\nОпубликуй своё задание или найди задание, которое сможешь выполнить.", tasks_keyboard())


@router.callback_query(F.data.startswith("create:"))
async def create_listing_start(callback: CallbackQuery, state: FSMContext) -> None:
    kind = callback.data.split(":")[1]
    if kind not in {"service", "task"}:
        await callback.answer("Неизвестный тип объявления.", show_alert=True)
        return
    await state.clear()
    await state.update_data(kind=kind)
    await state.set_state(ListingForm.title)
    await callback.answer()
    await callback.message.answer("Напиши короткое название объявления (3–60 символов).")


@router.message(ListingForm.title)
async def listing_title(message: Message, state: FSMContext) -> None:
    title = (message.text or "").strip()
    if not 3 <= len(title) <= 60:
        await message.answer("Название должно содержать от 3 до 60 символов.")
        return
    await state.update_data(title=title)
    await state.set_state(ListingForm.description)
    await message.answer("Подробно опиши услугу или задание (10–1500 символов).")


@router.message(ListingForm.description)
async def listing_description(message: Message, state: FSMContext) -> None:
    description = (message.text or "").strip()
    if not 10 <= len(description) <= 1500:
        await message.answer("Описание должно содержать от 10 до 1500 символов.")
        return
    await state.update_data(description=description)
    await state.set_state(ListingForm.price)
    await message.answer(
        "Укажи валюту и цену одним сообщением.\n"
        "Примеры: <code>USDT 5</code> или <code>TON 0.5</code>."
    )


@router.message(ListingForm.price)
async def listing_price(message: Message, state: FSMContext) -> None:
    parts = (message.text or "").strip().upper().split()
    if len(parts) != 2 or parts[0] not in {"USDT", "TON"}:
        await message.answer("Формат: <code>USDT 5</code> или <code>TON 0.5</code>.")
        return
    try:
        amount_atomic = to_atomic(parts[0], parts[1])
    except WalletError as exc:
        await message.answer(f"Цена указана неверно: {esc(exc)}")
        return
    await state.update_data(asset=parts[0], amount_atomic=amount_atomic)
    await state.set_state(ListingForm.deadline)
    await message.answer("Укажи срок выполнения или отправь дефис «-», если срок не важен.")


@router.message(ListingForm.deadline)
async def listing_deadline(message: Message, state: FSMContext, bot: Bot) -> None:
    deadline = (message.text or "").strip()
    if not deadline:
        await message.answer("Напиши срок текстом или отправь «-».")
        return
    if deadline == "-":
        deadline = "Не указан"
    data = await state.get_data()
    cursor = execute(
        """
        INSERT INTO listings(kind, author_id, title, description, price_rub, deadline, status, created_at, asset, amount_atomic)
        VALUES(?,?,?,?,0,?,'pending',?,?,?)
        """,
        (data["kind"], message.from_user.id, data["title"], data["description"], deadline[:100], now(), data["asset"], data["amount_atomic"]),
    )
    listing_id = cursor.lastrowid
    await state.clear()
    label = "услуга" if data["kind"] == "service" else "задание"
    await message.answer(
        f"✅ Твоя {label} отправлена модераторам на проверку.\n"
        f"Номер объявления: #{listing_id}\nПосле одобрения оно появится в каталоге.",
        reply_markup=main_keyboard(message.from_user.id),
    )
    markup = InlineKeyboardMarkup(inline_keyboard=[[btn("Открыть на проверку", f"mod:open:{listing_id}")]])
    await notify_mods(
        bot,
        f"🆕 <b>Новое объявление #{listing_id}</b>\n"
        f"<b>Тип:</b> {label}\n<b>Название:</b> {esc(data['title'])}\n"
        f"<b>Цена:</b> {crypto_money(data['asset'], data['amount_atomic'])}\n"
        f"<b>Автор:</b> {user_name(message.from_user.id)}\n\n{esc(data['description'])}",
        markup,
    )


@router.callback_query(F.data.startswith("browse:"))
async def browse_callback(callback: CallbackQuery) -> None:
    _, kind, page_value = callback.data.split(":")
    if kind not in {"service", "task"}:
        await callback.answer("Неизвестный раздел.", show_alert=True)
        return
    await callback.answer()
    await show_catalog(callback, kind, max(0, int(page_value)))


@router.callback_query(F.data.startswith("listing:"))
async def listing_callback(callback: CallbackQuery, state: FSMContext) -> None:
    _, action, value = callback.data.split(":")
    listing_id = int(value)
    listing = one("SELECT * FROM listings WHERE id=?", (listing_id,))
    if action == "open":
        if not listing or listing["status"] != "approved":
            await callback.answer("Объявление недоступно.", show_alert=True)
            return
        await callback.answer()
        await safe_edit(callback, listing_text(listing), listing_keyboard(listing, callback.from_user.id))
    elif action == "take":
        await create_order(callback, listing_id)
    elif action == "report":
        if not listing or listing["status"] != "approved":
            await callback.answer("Объявление недоступно.", show_alert=True)
            return
        await state.clear()
        await state.update_data(listing_id=listing_id)
        await state.set_state(ReportForm.reason)
        await callback.answer()
        await callback.message.answer("Опиши причину жалобы (5–1000 символов).")
    else:
        await callback.answer("Неизвестное действие.", show_alert=True)


@router.callback_query(F.data == "orders:mine")
async def my_orders(callback: CallbackQuery) -> None:
    rows = all_rows(
        """SELECT * FROM orders
           WHERE (buyer_id=? OR seller_id=?)
             AND id NOT IN (SELECT order_id FROM hidden_orders WHERE user_id=?)
           ORDER BY id DESC LIMIT 15""",
        (callback.from_user.id, callback.from_user.id, callback.from_user.id),
    )
    buttons = []
    for row in rows:
        label = {"in_progress": "в работе", "awaiting_review": "проверка", "completed": "завершён", "disputed": "спор", "cancelled": "отменён"}.get(row["status"], row["status"])
        buttons.append([btn(f"Заказ #{row['id']} · {label}", f"order:view:{row['id']}")])
    buttons.append([btn("⬅️ Главное меню", "menu:home")])
    text = "📦 <b>Мои заказы</b>\n\nВыбери заказ:" if rows else "📦 <b>Мои заказы</b>\n\nУ тебя пока нет заказов."
    await callback.answer()
    await safe_edit(callback, text, InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data == "my:listings")
async def my_listings(callback: CallbackQuery) -> None:
    uid = callback.from_user.id
    rows = all_rows("SELECT * FROM listings WHERE author_id=? ORDER BY id DESC LIMIT 25", (uid,))
    status_labels = {
        "pending": "на проверке",
        "approved": "опубликовано",
        "in_progress": "в работе",
        "completed": "завершено",
        "rejected": "отклонено",
        "deleted": "снято",
    }
    buttons = [
        [btn(f"#{row['id']} · {row['title'][:22]} · {status_labels.get(row['status'], row['status'])}", f"mylisting:view:{row['id']}")]
        for row in rows
    ]
    buttons.append([btn("➕ Создать услугу", "create:service", "success")])
    buttons.append([btn("📝 Опубликовать задание", "create:task", "primary")])
    buttons.append([btn("⬅️ Главное меню", "menu:home")])
    text = "🗂 <b>Мои объявления</b>\n\nВыбери объявление для просмотра и управления:" if rows else "🗂 <b>Мои объявления</b>\n\nТы пока ничего не публиковал."
    await callback.answer()
    await safe_edit(callback, text, InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("mylisting:"))
async def my_listing_detail(callback: CallbackQuery) -> None:
    _, action, value = callback.data.split(":")
    listing_id = int(value)
    listing = one("SELECT * FROM listings WHERE id=? AND author_id=?", (listing_id, callback.from_user.id))
    if not listing:
        await callback.answer("Объявление не найдено или принадлежит другому пользователю.", show_alert=True)
        return
    if action == "view":
        status_labels = {
            "pending": "На проверке",
            "approved": "Опубликовано",
            "in_progress": "В работе",
            "completed": "Завершено",
            "rejected": "Отклонено",
            "deleted": "Снято с публикации",
        }
        buttons = []
        if listing["status"] in ("pending", "approved", "in_progress"):
            buttons.append([btn("🗑 Снять объявление", f"mylisting:delete:{listing_id}", "danger")])
        buttons.append([btn("⬅️ Мои объявления", "my:listings")])
        await callback.answer()
        await safe_edit(
            callback,
            f"🗂 <b>Моё объявление #{listing_id}</b>\n\n{listing_text(listing)}\n\n"
            f"<b>Статус:</b> {status_labels.get(listing['status'], listing['status'])}\n"
            "Снятие объявления убирает его из каталога, но не удаляет историю уже созданных заказов.",
            InlineKeyboardMarkup(inline_keyboard=buttons),
        )
    elif action == "delete":
        if listing["status"] not in ("pending", "approved", "in_progress"):
            await callback.answer("Это объявление уже нельзя снять.", show_alert=True)
            return
        execute("UPDATE listings SET status='deleted' WHERE id=? AND author_id=?", (listing_id, callback.from_user.id))
        await callback.answer("Объявление снято с публикации.")
        await safe_edit(
            callback,
            f"🗑 Объявление #{listing_id} снято с публикации. История заказов сохранена.",
            InlineKeyboardMarkup(inline_keyboard=[[btn("🗂 Мои объявления", "my:listings")]]),
        )
    else:
        await callback.answer("Неизвестное действие.", show_alert=True)


def wallet_keyboard(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [btn("📥 Пополнить (только DEMO)", "wallet:demo_topup", "success")] if user_id in ADMIN_IDS else [],
        [btn("📤 Запросить вывод (DEMO)", "wallet:withdraw", "primary")],
        [btn("🌐 Открыть Mini App", "menu:open_app", "success")],
        [btn("⬅️ Главное меню", "menu:home")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=[row for row in rows if row])


def wallet_text(user_id: int) -> str:
    ledger = WalletLedger(db)
    usdt = ledger.get_balance(user_id, "USDT")
    ton = ledger.get_balance(user_id, "TON")
    return (
        "💎 <b>SchoolMarket Wallet</b>\n\n"
        f"<b>USDT доступно:</b> {crypto_money('USDT', usdt.available)}\n"
        f"<b>USDT зарезервировано:</b> {crypto_money('USDT', usdt.locked)}\n"
        f"<b>USDT ожидает вывода:</b> {crypto_money('USDT', usdt.withdrawal_pending)}\n\n"
        f"<b>TON доступно:</b> {crypto_money('TON', ton.available)}\n"
        f"<b>TON зарезервировано:</b> {crypto_money('TON', ton.locked)}\n"
        f"<b>TON ожидает вывода:</b> {crypto_money('TON', ton.withdrawal_pending)}\n\n"
        "⚠️ Это демонстрационный внутренний баланс. Никакие реальные криптоактивы не зачисляются и не отправляются."
    )


@router.callback_query(F.data == "wallet:home")
async def wallet_home(callback: CallbackQuery) -> None:
    await callback.answer()
    await safe_edit(callback, wallet_text(callback.from_user.id), wallet_keyboard(callback.from_user.id))


@router.callback_query(F.data == "wallet:demo_topup")
async def wallet_demo_topup(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    if user_id not in ADMIN_IDS:
        await callback.answer("Демо-пополнение доступно только администратору.", show_alert=True)
        return
    ledger = WalletLedger(db)
    ledger.demo_credit(user_id, "USDT", "25")
    ledger.demo_credit(user_id, "TON", "2")
    await callback.answer("Зачислены тестовые единицы, не криптовалюта.")
    await safe_edit(callback, wallet_text(user_id), wallet_keyboard(user_id))


@router.callback_query(F.data == "wallet:withdraw")
async def wallet_withdraw_start(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(WithdrawalForm.amount)
    await callback.answer()
    await callback.message.answer(
        "Укажи валюту и сумму для тестовой заявки на вывод.\n"
        "Например: <code>USDT 2</code> или <code>TON 0.5</code>.\n"
        "Реальный перевод отключён."
    )


@router.message(WithdrawalForm.amount)
async def wallet_withdraw_amount(message: Message, state: FSMContext) -> None:
    parts = (message.text or "").strip().upper().split()
    if len(parts) != 2 or parts[0] not in {"USDT", "TON"}:
        await message.answer("Формат: <code>USDT 2</code> или <code>TON 0.5</code>.")
        return
    try:
        amount_atomic = to_atomic(parts[0], parts[1])
    except WalletError as exc:
        await message.answer(f"Неверная сумма: {esc(exc)}")
        return
    await state.update_data(asset=parts[0], amount=parts[1], amount_atomic=amount_atomic)
    await state.set_state(WithdrawalForm.destination)
    await message.answer("Отправь тестовый TON-адрес для заявки. Никакая транзакция не будет отправлена.")


@router.message(WithdrawalForm.destination)
async def wallet_withdraw_destination(message: Message, state: FSMContext) -> None:
    destination = (message.text or "").strip()
    if not 40 <= len(destination) <= 128:
        await message.answer("Проверь адрес: длина должна быть от 40 до 128 символов.")
        return
    data = await state.get_data()
    try:
        withdrawal_id = WalletLedger(db).request_withdrawal(
            message.from_user.id, data["asset"], data["amount"], destination
        )
    except WalletError as exc:
        await message.answer(f"Не удалось создать заявку: {esc(exc)}")
        await state.clear()
        return
    await state.clear()
    await message.answer(
        f"✅ Тестовая заявка на вывод #{withdrawal_id} создана.\n"
        f"Сумма: {crypto_money(data['asset'], data['amount_atomic'])}\n"
        "Статус: ожидает проверки. Реальный перевод не отправляется.",
        reply_markup=wallet_keyboard(message.from_user.id),
    )
    await notify_mods(
        message.bot,
        f"📤 <b>Тестовая заявка на вывод #{withdrawal_id}</b>\n"
        f"Пользователь: {user_name(message.from_user.id)}\n"
        f"Сумма: {crypto_money(data['asset'], data['amount_atomic'])}\n"
        f"Адрес: <code>{esc(destination)}</code>\n"
        "Реальная отправка отключена.",
    )


@router.callback_query(F.data == "profile")
async def profile(callback: CallbackQuery) -> None:
    uid = callback.from_user.id
    listings = one("SELECT COUNT(*) AS n FROM listings WHERE author_id=?", (uid,))["n"]
    orders = one("SELECT COUNT(*) AS n FROM orders WHERE buyer_id=? OR seller_id=?", (uid, uid))["n"]
    await callback.answer()
    await safe_edit(
        callback,
        f"👤 <b>Профиль</b>\n\nПользователь: {user_name(uid)}\n"
        f"Telegram ID: <code>{uid}</code>\nОбъявлений: {listings}\nЗаказов: {orders}\n\n"
        "Баланс и выплаты появятся после подключения платёжной системы.",
        InlineKeyboardMarkup(inline_keyboard=[[btn("⬅️ Главное меню", "menu:home")]]),
    )


@router.callback_query(F.data.startswith("order:"))
async def order_callback(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    _, action, value = callback.data.split(":")
    order_id = int(value)
    order = one("SELECT * FROM orders WHERE id=?", (order_id,))
    if not order:
        await callback.answer("Заказ не найден.", show_alert=True)
        return
    uid = callback.from_user.id
    participant = uid in (order["buyer_id"], order["seller_id"])
    joined = one("SELECT 1 FROM order_moderators WHERE order_id=? AND user_id=?", (order_id, uid))

    if action == "view":
        if not participant and not is_moderator(uid):
            await callback.answer("Нет доступа к заказу.", show_alert=True)
            return
        await callback.answer()
        await safe_edit(callback, order_text(order), order_keyboard(order, uid))
    elif action == "chat":
        if not participant and not (is_moderator(uid) and joined):
            await callback.answer("Сначала подключись к заказу как модератор.", show_alert=True)
            return
        await state.clear()
        await state.update_data(order_id=order_id)
        await state.set_state(OrderChat.active)
        await callback.answer()
        await callback.message.answer(
            f"💬 <b>Чат заказа #{order_id} открыт.</b>\n"
            "Пиши сообщения, отправляй фото, видео, документы и голосовые — бот перешлёт их участникам.\n\n"
            "Для выхода отправь /stopchat."
        )
    elif action == "join":
        if not is_moderator(uid):
            await callback.answer("Только модератор может подключиться.", show_alert=True)
            return
        execute(
            "INSERT OR IGNORE INTO order_moderators(order_id, user_id, joined_at) VALUES(?,?,?)",
            (order_id, uid, now()),
        )
        audit(uid, "join_order_chat", "order", order_id)
        await callback.answer("Ты подключён к чату.")
        for person_id in (order["buyer_id"], order["seller_id"]):
            try:
                await bot.send_message(person_id, f"🛡 Модератор {user_name(uid)} подключился к чату заказа #{order_id}.")
            except (TelegramBadRequest, TelegramForbiddenError):
                pass
        history = all_rows("SELECT * FROM order_messages WHERE order_id=? ORDER BY id DESC LIMIT 50", (order_id,))
        await callback.message.answer(f"🛡 Ты подключён к заказу #{order_id}. Последние сообщения:")
        for item in reversed(history):
            try:
                await bot.copy_message(chat_id=uid, from_chat_id=item["source_chat_id"], message_id=item["source_message_id"])
            except TelegramBadRequest:
                continue
        await callback.message.answer(order_text(order), reply_markup=order_keyboard(order, uid))
    elif action == "pay_demo":
        if uid != order["buyer_id"] or order["status"] != "in_progress":
            await callback.answer("Оплатить этот заказ сейчас нельзя.", show_alert=True)
            return
        if order["payment_status"] == "demo_escrow":
            await callback.answer("Средства уже зарезервированы.", show_alert=True)
            return
        listing = one("SELECT asset, amount_atomic FROM listings WHERE id=?", (order["listing_id"],))
        try:
            WalletLedger(db).hold_for_order(
                order_id, order["buyer_id"], order["seller_id"],
                listing["asset"], from_atomic(listing["asset"], int(listing["amount_atomic"]))
            )
        except WalletError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        execute("UPDATE orders SET payment_status='demo_escrow', updated_at=? WHERE id=?", (now(), order_id))
        updated_order = one("SELECT * FROM orders WHERE id=?", (order_id,))
        await callback.answer("Тестовая сумма зарезервирована.")
        await safe_edit(
            callback,
            order_text(updated_order) + "\n\n✅ Тестовая оплата зарезервирована во внутреннем балансе.",
            order_keyboard(updated_order, uid),
        )
        for person_id in (order["buyer_id"], order["seller_id"]):
            if person_id != uid:
                try:
                    await bot.send_message(person_id, f"💳 Заказ #{order_id}: тестовый баланс зарезервирован. Реальных средств нет.")
                except (TelegramBadRequest, TelegramForbiddenError):
                    pass
    elif action == "cancel":
        if not participant or order["status"] not in ("in_progress", "awaiting_review"):
            await callback.answer("Этот заказ нельзя отменить на текущем этапе.", show_alert=True)
            return
        hold = one("SELECT status FROM wallet_order_holds WHERE order_id=?", (order_id,))
        if hold and hold["status"] == "held":
            try:
                WalletLedger(db).refund_order(order_id)
            except WalletError as exc:
                await callback.answer(f"Не удалось вернуть резерв: {esc(exc)}", show_alert=True)
                return
            execute("UPDATE orders SET payment_status='demo_refunded' WHERE id=?", (order_id,))
        execute("UPDATE orders SET status='cancelled', updated_at=? WHERE id=? AND status IN ('in_progress','awaiting_review')", (now(), order_id))
        if order["kind"] == "task":
            execute("UPDATE listings SET status='approved' WHERE id=? AND status='in_progress'", (order["listing_id"],))
        audit(uid, "cancel_order", "order", order_id)
        await callback.answer("Заказ отменён.")
        for person_id in (order["buyer_id"], order["seller_id"]):
            try:
                await bot.send_message(person_id, f"✖️ Заказ #{order_id} отменён участником сделки. В этой версии платежи не подключены.")
            except (TelegramBadRequest, TelegramForbiddenError):
                pass
        updated_order = one("SELECT * FROM orders WHERE id=?", (order_id,))
        await safe_edit(callback, order_text(updated_order), order_keyboard(updated_order, uid))
    elif action == "hide":
        if not participant or order["status"] not in ("completed", "cancelled"):
            await callback.answer("Скрыть можно только завершённый или отменённый заказ.", show_alert=True)
            return
        execute("INSERT OR IGNORE INTO hidden_orders(order_id, user_id, hidden_at) VALUES(?,?,?)", (order_id, uid, now()))
        await callback.answer("Заказ скрыт из твоего списка.")
        await safe_edit(callback, "🗑 Заказ скрыт из твоего списка. История сделки сохранена.", InlineKeyboardMarkup(inline_keyboard=[[btn("📦 Мои заказы", "orders:mine")]]))
    elif action == "ready":
        if uid != order["seller_id"] or order["status"] != "in_progress":
            await callback.answer("Это действие сейчас недоступно.", show_alert=True)
            return
        if order["payment_status"] != "demo_escrow":
            await callback.answer("Сначала покупатель должен оплатить заказ из внутреннего баланса (DEMO).", show_alert=True)
            return
        execute("UPDATE orders SET status='awaiting_review', updated_at=? WHERE id=?", (now(), order_id))
        updated = one("SELECT * FROM orders WHERE id=?", (order_id,))
        await callback.answer("Отправлено на подтверждение.")
        try:
            await bot.send_message(
                order["buyer_id"],
                f"✅ Исполнитель отметил заказ #{order_id} как выполненный. Проверь результат в чате.",
                reply_markup=order_keyboard(updated, order["buyer_id"]),
            )
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
        await callback.message.answer("Результат отправлен покупателю.")
    elif action == "complete":
        if uid != order["buyer_id"] or order["status"] != "awaiting_review":
            await callback.answer("Сначала исполнитель должен отправить результат.", show_alert=True)
            return
        try:
            WalletLedger(db).settle_order(order_id)
        except WalletError as exc:
            await callback.answer(f"Не удалось распределить резерв: {esc(exc)}", show_alert=True)
            return
        execute("UPDATE orders SET status='completed', payment_status='demo_settled', updated_at=? WHERE id=?", (now(), order_id))
        if order["kind"] == "task":
            execute("UPDATE listings SET status='completed' WHERE id=?", (order["listing_id"],))
        await callback.answer("Заказ завершён.")
        for person_id in (order["buyer_id"], order["seller_id"]):
            try:
                await bot.send_message(person_id, f"✅ Заказ #{order_id} завершён. Платежи не подключены.")
            except (TelegramBadRequest, TelegramForbiddenError):
                pass
    elif action == "report":
        if not participant:
            await callback.answer("Только участник заказа может пожаловаться.", show_alert=True)
            return
        await state.clear()
        await state.update_data(order_id=order_id)
        await state.set_state(ReportForm.reason)
        await callback.answer()
        await callback.message.answer("Опиши проблему по заказу (5–1000 символов).")
    else:
        await callback.answer("Неизвестное действие.", show_alert=True)


@router.message(ReportForm.reason)
async def report_reason(message: Message, state: FSMContext, bot: Bot) -> None:
    reason = (message.text or "").strip()
    if not 5 <= len(reason) <= 1000:
        await message.answer("Причина должна содержать от 5 до 1000 символов.")
        return
    data = await state.get_data()
    listing_id = data.get("listing_id")
    order_id = data.get("order_id")
    cursor = execute(
        "INSERT INTO reports(reporter_id, listing_id, order_id, reason, status, created_at) VALUES(?,?,?,?,'open',?)",
        (message.from_user.id, listing_id, order_id, reason, now()),
    )
    report_id = cursor.lastrowid
    await state.clear()
    await message.answer(f"🚩 Жалоба #{report_id} отправлена модераторам.")
    await notify_mods(
        bot,
        f"🚩 <b>Жалоба #{report_id}</b>\nОтправитель: {user_name(message.from_user.id)}\n"
        f"Объявление: {listing_id or '—'}\nЗаказ: {order_id or '—'}\n\nПричина: {esc(reason)}",
        report_keyboard(report_id, order_id),
    )


@router.message(OrderChat.active)
async def relay_order_message(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    order_id = data.get("order_id")
    order = one("SELECT * FROM orders WHERE id=?", (order_id,)) if order_id else None
    if not order:
        await state.clear()
        await message.answer("Заказ не найден. Чат закрыт.")
        return
    uid = message.from_user.id
    participant = uid in (order["buyer_id"], order["seller_id"])
    joined = one("SELECT 1 FROM order_moderators WHERE order_id=? AND user_id=?", (order_id, uid))
    if not participant and not (is_moderator(uid) and joined):
        await state.clear()
        await message.answer("У тебя нет доступа к этому чату.")
        return
    if message.text and message.text.startswith("/"):
        await message.answer("Команды не пересылаются. Для выхода используй /stopchat.")
        return
    execute(
        "INSERT INTO order_messages(order_id, sender_id, source_chat_id, source_message_id, created_at) VALUES(?,?,?,?,?)",
        (order_id, uid, message.chat.id, message.message_id, now()),
    )
    body = message.text or message.caption or ""
    if not body:
        body = "[Фото/видео/файл — открой переписку в Telegram]"
    message_type = "text" if message.text or message.caption else "attachment"
    execute(
        "INSERT INTO app_messages(order_id, sender_id, body, message_type, source) VALUES(?,?,?,?, 'telegram')",
        (order_id, uid, body[:4000], message_type),
    )
    recipients = {order["buyer_id"], order["seller_id"]}
    recipients.update(row["user_id"] for row in all_rows("SELECT user_id FROM order_moderators WHERE order_id=?", (order_id,)))
    recipients.discard(uid)
    for recipient in recipients:
        try:
            await bot.send_message(recipient, f"💬 <b>Заказ #{order_id}</b> · сообщение от {user_name(uid)}")
            await bot.copy_message(chat_id=recipient, from_chat_id=message.chat.id, message_id=message.message_id)
        except (TelegramBadRequest, TelegramForbiddenError):
            logger.info("Could not relay order message to %s", recipient)


@router.callback_query(F.data == "mod:home")
async def mod_home(callback: CallbackQuery) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    pending = one("SELECT COUNT(*) AS n FROM listings WHERE status='pending'")["n"]
    reports = one("SELECT COUNT(*) AS n FROM reports WHERE status='open'")["n"]
    bans = one("SELECT COUNT(*) AS n FROM bans WHERE active=1")["n"]
    await callback.answer()
    await safe_edit(
        callback,
        f"🛡 <b>Панель модератора</b>\n\nНа проверке: {pending}\nЖалоб: {reports}\nАктивных банов: {bans}\n\nВыбери раздел:",
        moderator_keyboard(),
    )


@router.callback_query(F.data == "mod:queue")
async def mod_queue(callback: CallbackQuery) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    rows = all_rows("SELECT * FROM listings WHERE status='pending' ORDER BY id LIMIT 20")
    buttons = [[btn(f"#{row['id']} · {row['title'][:24]} · {crypto_money(row['asset'], row['amount_atomic']) if row['amount_atomic'] else 'цена не задана'}", f"mod:open:{row['id']}")] for row in rows]
    buttons.append([btn("⬅️ Панель", "mod:home")])
    text = "⏳ <b>Объявления на проверке</b>" if rows else "✅ Очередь проверки пуста."
    await callback.answer()
    await safe_edit(callback, text, InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("mod:open:"))
async def mod_open_listing(callback: CallbackQuery) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    listing_id = int(callback.data.split(":")[2])
    listing = one("SELECT * FROM listings WHERE id=?", (listing_id,))
    if not listing:
        await callback.answer("Объявление не найдено.", show_alert=True)
        return
    buttons = []
    if listing["status"] == "pending":
        buttons.append([btn("✅ Одобрить", f"mod:approve:{listing_id}"), btn("❌ Отклонить", f"mod:reject:{listing_id}")])
    if listing["status"] in ("pending", "approved", "in_progress"):
        buttons.append([btn("🗑 Удалить объявление", f"mod:delete:{listing_id}")])
    buttons.append([btn("⛔ Заблокировать автора", f"mod:ban:{listing['author_id']}")])
    buttons.append([btn("⬅️ Очередь", "mod:queue")])
    await callback.answer()
    await safe_edit(callback, f"🛡 <b>Объявление #{listing_id}</b>\n\n{listing_text(listing)}\n\nСтатус: {esc(listing['status'])}", InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("mod:approve:"))
async def mod_approve(callback: CallbackQuery) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    listing_id = int(callback.data.split(":")[2])
    updated = execute(
        "UPDATE listings SET status='approved', reviewed_by=?, review_note=NULL WHERE id=? AND status='pending'",
        (callback.from_user.id, listing_id),
    )
    audit(callback.from_user.id, "approve_listing", "listing", listing_id)
    listing = one("SELECT * FROM listings WHERE id=?", (listing_id,))
    if updated.rowcount and listing:
        try:
            await callback.bot.send_message(listing["author_id"], f"✅ Твоё объявление «{esc(listing['title'])}» опубликовано.")
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
    await callback.answer("Объявление одобрено." if updated.rowcount else "Объявление уже обработано.")
    await safe_edit(callback, f"✅ Объявление #{listing_id} обработано.", moderator_keyboard())


@router.callback_query(F.data.startswith("mod:reject:"))
async def mod_reject(callback: CallbackQuery) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    listing_id = int(callback.data.split(":")[2])
    listing = one("SELECT * FROM listings WHERE id=?", (listing_id,))
    execute("UPDATE listings SET status='rejected', reviewed_by=?, review_note='Отклонено модератором' WHERE id=? AND status='pending'", (callback.from_user.id, listing_id))
    audit(callback.from_user.id, "reject_listing", "listing", listing_id)
    if listing:
        try:
            await callback.bot.send_message(listing["author_id"], f"❌ Объявление «{esc(listing['title'])}» отклонено модератором.")
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
    await callback.answer("Объявление отклонено.")
    await safe_edit(callback, f"❌ Объявление #{listing_id} отклонено.", moderator_keyboard())


@router.callback_query(F.data.startswith("mod:delete:"))
async def mod_delete(callback: CallbackQuery) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    listing_id = int(callback.data.split(":")[2])
    listing = one("SELECT * FROM listings WHERE id=?", (listing_id,))
    if not listing:
        await callback.answer("Объявление не найдено.", show_alert=True)
        return
    execute("UPDATE listings SET status='deleted', reviewed_by=? WHERE id=?", (callback.from_user.id, listing_id))
    audit(callback.from_user.id, "delete_listing", "listing", listing_id)
    try:
        await callback.bot.send_message(listing["author_id"], f"🗑 Объявление «{esc(listing['title'])}» удалено модератором.")
    except (TelegramBadRequest, TelegramForbiddenError):
        pass
    await callback.answer("Объявление удалено.")
    await safe_edit(callback, f"🗑 Объявление #{listing_id} удалено из каталога.", moderator_keyboard())


@router.callback_query(F.data.startswith("mod:ban:"))
async def mod_ban_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    target_id = int(callback.data.split(":")[2])
    if target_id in ADMIN_IDS:
        await callback.answer("Нельзя заблокировать главного администратора.", show_alert=True)
        return
    await state.clear()
    await state.update_data(target_id=target_id)
    await state.set_state(BanForm.duration)
    await callback.answer()
    await callback.message.answer(f"Укажи срок бана для пользователя {target_id}: 30m, 12h, 7d или forever.")


@router.message(BanForm.duration)
async def mod_ban_duration(message: Message, state: FSMContext) -> None:
    valid, until_ts = parse_duration(message.text or "")
    if not valid:
        await message.answer("Неверный формат. Примеры: 30m, 12h, 7d, forever.")
        return
    await state.update_data(until_ts=until_ts)
    await state.set_state(BanForm.reason)
    await message.answer("Теперь укажи причину блокировки.")


@router.message(BanForm.reason)
async def mod_ban_reason(message: Message, state: FSMContext, bot: Bot) -> None:
    reason = (message.text or "").strip()
    if not 3 <= len(reason) <= 500:
        await message.answer("Причина должна содержать от 3 до 500 символов.")
        return
    data = await state.get_data()
    target_id = data["target_id"]
    set_ban(target_id, message.from_user.id, reason, data["until_ts"])
    audit(message.from_user.id, "ban", "user", target_id, reason)
    await state.clear()
    await message.answer(f"⛔ Пользователь {target_id} заблокирован.\nПричина: {esc(reason)}")
    await notify_banned(bot, target_id)


@router.callback_query(F.data == "mod:bans")
async def mod_bans(callback: CallbackQuery) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    rows = all_rows("SELECT * FROM bans WHERE active=1 ORDER BY id DESC LIMIT 20")
    buttons = []
    for row in rows:
        expiry = "навсегда" if row["until_ts"] is None else datetime.fromtimestamp(row["until_ts"], timezone.utc).strftime("%d.%m %H:%M UTC")
        buttons.append([btn(f"ID {row['user_id']} · до {expiry}", f"mod:unban:{row['user_id']}")])
    buttons.append([btn("⬅️ Панель", "mod:home")])
    text = "⛔ <b>Активные баны</b>\nНажми на пользователя, чтобы снять блокировку." if rows else "Активных банов нет."
    await callback.answer()
    await safe_edit(callback, text, InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("mod:unban:"))
async def mod_unban(callback: CallbackQuery, bot: Bot) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    target_id = int(callback.data.split(":")[2])
    execute("UPDATE bans SET active=0 WHERE user_id=? AND active=1", (target_id,))
    audit(callback.from_user.id, "unban", "user", target_id)
    try:
        await bot.send_message(target_id, "✅ Модератор снял блокировку. Доступ к SchoolMarket восстановлен.")
    except (TelegramBadRequest, TelegramForbiddenError):
        pass
    await callback.answer("Блокировка снята.")
    await safe_edit(callback, f"✅ Блокировки пользователя {target_id} сняты.", moderator_keyboard())


@router.callback_query(F.data == "mod:reports")
async def mod_reports(callback: CallbackQuery) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    rows = all_rows("SELECT * FROM reports WHERE status='open' ORDER BY id DESC LIMIT 20")
    buttons = []
    for row in rows:
        target = f"заказ #{row['order_id']}" if row["order_id"] else f"объявление #{row['listing_id']}"
        buttons.append([btn(f"Жалоба #{row['id']} · {target}", f"mod:report:{row['id']}")])
    buttons.append([btn("⬅️ Панель", "mod:home")])
    await callback.answer()
    await safe_edit(callback, "🚩 <b>Открытые жалобы</b>" if rows else "Жалоб нет.", InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("mod:report:"))
async def mod_report_detail(callback: CallbackQuery) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    report_id = int(callback.data.split(":")[2])
    report = one("SELECT * FROM reports WHERE id=?", (report_id,))
    if not report:
        await callback.answer("Жалоба не найдена.", show_alert=True)
        return
    await callback.answer()
    await safe_edit(
        callback,
        f"🚩 <b>Жалоба #{report_id}</b>\nОтправитель: {user_name(report['reporter_id'])}\n"
        f"Объявление: {report['listing_id'] or '—'}\nЗаказ: {report['order_id'] or '—'}\n\n"
        f"Причина:\n{esc(report['reason'])}",
        report_keyboard(report_id, report["order_id"]),
    )


@router.callback_query(F.data.startswith("mod:close-report:"))
async def mod_close_report(callback: CallbackQuery) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    report_id = int(callback.data.split(":")[2])
    execute("UPDATE reports SET status='closed' WHERE id=?", (report_id,))
    audit(callback.from_user.id, "close_report", "report", report_id)
    await callback.answer("Жалоба закрыта.")
    await safe_edit(callback, f"✅ Жалоба #{report_id} закрыта.", moderator_keyboard())


@router.callback_query(F.data == "mod:withdrawals")
async def mod_withdrawals(callback: CallbackQuery) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    rows = WalletLedger(db).list_pending_withdrawals()
    buttons = [
        [btn(
            f"#{row['id']} · {crypto_money(row['asset'], row['amount_atomic'])} · ID {row['user_id']}",
            f"mod:withdrawal:{row['id']}"
        )]
        for row in rows
    ]
    buttons.append([btn("⬅️ Панель", "mod:home")])
    await callback.answer()
    await safe_edit(
        callback,
        "📤 <b>Тестовые заявки на вывод</b>\n\n"
        "Здесь можно отклонить заявку и вернуть тестовый баланс. Реальные транзакции не отправляются."
        if rows else "📭 Нет ожидающих тестовых заявок на вывод.",
        InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.callback_query(F.data.startswith("mod:withdrawal:"))
async def mod_withdrawal_detail(callback: CallbackQuery) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    withdrawal_id = int(callback.data.split(":")[2])
    row = one("SELECT * FROM wallet_withdrawals WHERE id=?", (withdrawal_id,))
    if not row:
        await callback.answer("Заявка не найдена.", show_alert=True)
        return
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [btn("❌ Отклонить и вернуть тестовый баланс", f"mod:withdrawal_reject:{withdrawal_id}", "danger")],
        [btn("⬅️ К заявкам", "mod:withdrawals")],
    ])
    await callback.answer()
    await safe_edit(
        callback,
        f"📤 <b>Заявка на вывод #{withdrawal_id}</b>\n"
        f"<b>Пользователь:</b> {user_name(row['user_id'])}\n"
        f"<b>Сумма:</b> {crypto_money(row['asset'], row['amount_atomic'])}\n"
        f"<b>Адрес:</b> <code>{esc(row['destination'])}</code>\n"
        f"<b>Статус:</b> {esc(row['status'])}\n\n"
        "Это тестовая запись. Перевод не отправляется.",
        markup,
    )


@router.callback_query(F.data.startswith("mod:withdrawal_reject:"))
async def mod_withdrawal_reject(callback: CallbackQuery, bot: Bot) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    withdrawal_id = int(callback.data.split(":")[2])
    row = one("SELECT * FROM wallet_withdrawals WHERE id=?", (withdrawal_id,))
    if not row:
        await callback.answer("Заявка не найдена.", show_alert=True)
        return
    try:
        WalletLedger(db).reject_withdrawal(withdrawal_id, callback.from_user.id)
    except WalletError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    audit(callback.from_user.id, "reject_demo_withdrawal", "withdrawal", withdrawal_id)
    try:
        await bot.send_message(
            row["user_id"],
            f"❌ Тестовая заявка на вывод #{withdrawal_id} отклонена. Тестовый баланс возвращён.",
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        pass
    await callback.answer("Заявка отклонена, демо-баланс возвращён.")
    await safe_edit(
        callback,
        f"✅ Тестовая заявка #{withdrawal_id} отклонена. Тестовый баланс возвращён.",
        InlineKeyboardMarkup(inline_keyboard=[[btn("📤 К заявкам на вывод", "mod:withdrawals")]]),
    )


@router.callback_query(F.data == "mod:orders")
async def mod_orders(callback: CallbackQuery) -> None:
    if not is_moderator(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    rows = all_rows("SELECT * FROM orders ORDER BY id DESC LIMIT 15")
    buttons = [[btn(f"Заказ #{row['id']} · {row['status']}", f"order:view:{row['id']}")] for row in rows]
    buttons.append([btn("⬅️ Панель", "mod:home")])
    await callback.answer()
    await safe_edit(callback, "📦 <b>Последние заказы</b>" if rows else "Заказов пока нет.", InlineKeyboardMarkup(inline_keyboard=buttons))


@router.message()
async def fallback(message: Message) -> None:
    await message.answer("Используй кнопки главного меню. Отправь /start, чтобы открыть меню.", reply_markup=main_keyboard(message.from_user.id))


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN. Скопируй .env.example в .env и вставь токен от @BotFather.")
    init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dispatcher = Dispatcher(storage=MemoryStorage())
    ban_middleware = BanMiddleware(bot)
    dispatcher.message.outer_middleware(ban_middleware)
    dispatcher.callback_query.outer_middleware(ban_middleware)
    dispatcher.include_router(router)
    await bot.set_my_commands([
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="myid", description="Мой Telegram ID"),
        BotCommand(command="help", description="Помощь"),
        BotCommand(command="stopchat", description="Выйти из чата заказа"),
        BotCommand(command="admin", description="Панель модератора"),
    ])
    if WEBAPP_URL.startswith("https://"):
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="SchoolMarket",
                web_app=WebAppInfo(url=WEBAPP_URL),
            )
        )
    asyncio.create_task(ban_worker(bot))
    logger.info("SchoolMarket started. Moderators configured: %s", len(MODERATOR_IDS))
    try:
        await dispatcher.start_polling(bot)
    finally:
        await bot.session.close()
        db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("SchoolMarket stopped.")
