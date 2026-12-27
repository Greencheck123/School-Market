from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from wallet_ledger import WalletLedger, WalletError, from_atomic, to_atomic

BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = os.getenv("DATABASE_PATH", str(BASE_DIR / "schoolmarket.db"))
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
PAYMENT_LINK_SECRET = os.getenv("PAYMENT_LINK_SECRET", "").strip()
PAYMENT_WEBHOOK_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET", "").strip()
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
DEMO_WALLET_MODE = os.getenv("DEMO_WALLET_MODE", "1").lower() in {"1", "true", "yes"}
APP_ORIGIN = os.getenv("APP_ORIGIN", "https://greencheck123.github.io").strip().rstrip("/")

app = FastAPI(title="SchoolMarket API", version="0.2.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[APP_ORIGIN, "http://localhost:8000", "http://127.0.0.1:8000"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Telegram-Init-Data"],
)


def connect_db() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH, timeout=15, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA journal_mode=WAL")
    return connection


def migrate_db() -> None:
    # Create the bot's original tables before applying Mini App migrations.
    import main as bot_module
    bot_module.init_db()
    db = connect_db()
    try:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS app_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                message_type TEXT NOT NULL DEFAULT 'text',
                source TEXT NOT NULL DEFAULT 'miniapp',
                created_at INTEGER NOT NULL DEFAULT (unixepoch())
            );
            CREATE INDEX IF NOT EXISTS idx_app_messages_order
                ON app_messages(order_id, id);

            CREATE TABLE IF NOT EXISTS hidden_orders (
                order_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                hidden_at INTEGER NOT NULL,
                PRIMARY KEY(order_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS external_payment_confirmations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL UNIQUE,
                provider_reference TEXT NOT NULL UNIQUE,
                asset TEXT NOT NULL CHECK(asset IN ('TON', 'USDT')),
                amount_atomic INTEGER NOT NULL CHECK(amount_atomic > 0),
                created_at INTEGER NOT NULL DEFAULT (unixepoch())
            );
            """
        )
        columns = {row["name"] for row in db.execute("PRAGMA table_info(listings)").fetchall()}
        if "asset" not in columns:
            db.execute("ALTER TABLE listings ADD COLUMN asset TEXT NOT NULL DEFAULT 'TON'")
        if "amount_atomic" not in columns:
            db.execute("ALTER TABLE listings ADD COLUMN amount_atomic INTEGER NOT NULL DEFAULT 0")
        # Previous MVP stored prices in RUB. Never reinterpret those values as crypto.
        db.execute(
            "UPDATE listings SET status='needs_reprice' "
            "WHERE amount_atomic=0 AND price_rub>0 AND status IN ('approved','pending')"
        )
        db.commit()
        WalletLedger(db).init_schema()
    finally:
        db.close()


@app.on_event("startup")
async def on_startup() -> None:
    migrate_db()


def validate_init_data(init_data: str) -> dict[str, Any]:
    if not BOT_TOKEN:
        raise HTTPException(503, "Telegram bot token is not configured on the API server.")
    if not init_data:
        raise HTTPException(401, "Open SchoolMarket inside Telegram to sign in.")
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=False))
        received_hash = pairs.pop("hash", "")
        auth_date = int(pairs.get("auth_date", "0"))
    except (ValueError, TypeError):
        raise HTTPException(401, "Invalid Telegram initData.")
    if not received_hash or auth_date <= 0 or time.time() - auth_date > 86400 or auth_date > time.time() + 60:
        raise HTTPException(401, "Telegram session expired. Reopen the Mini App.")
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    calculated = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        raise HTTPException(401, "Telegram session signature is invalid.")
    try:
        user = json.loads(pairs["user"])
        user_id = int(user["id"])
    except (KeyError, ValueError, TypeError, json.JSONDecodeError):
        raise HTTPException(401, "Telegram user data is missing.")
    return {"id": user_id, "username": user.get("username"), "full_name": " ".join(
        part for part in [user.get("first_name"), user.get("last_name")] if part
    )}


async def current_user(
    x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
) -> dict[str, Any]:
    user = validate_init_data(x_telegram_init_data or "")
    db = connect_db()
    try:
        ban = db.execute(
            "SELECT id, reason, until_ts FROM bans WHERE user_id=? AND active=1 ORDER BY id DESC LIMIT 1",
            (user["id"],),
        ).fetchone()
        if ban:
            if ban["until_ts"] is not None and int(ban["until_ts"]) <= int(time.time()):
                db.execute("UPDATE bans SET active=0 WHERE id=?", (ban["id"],))
                db.commit()
            else:
                expiry = "навсегда" if ban["until_ts"] is None else time.strftime("%d.%m.%Y %H:%M UTC", time.gmtime(ban["until_ts"]))
                raise HTTPException(
                    403,
                    f"Доступ заблокирован. Причина: {ban['reason']}. Срок: {expiry}. Номер бана: #{ban['id']}.",
                )
        save_user(db, user)
        return user
    finally:
        db.close()


def save_user(db: sqlite3.Connection, user: dict[str, Any]) -> None:
    db.execute(
        """
        INSERT INTO users(user_id, username, full_name, created_at)
        VALUES(?,?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, full_name=excluded.full_name
        """,
        (user["id"], user.get("username"), user.get("full_name") or "", int(time.time())),
    )
    db.commit()


def is_mod(user_id: int) -> bool:
    return user_id in MODERATOR_IDS


def money(asset: str, amount: int) -> str:
    return f"{from_atomic(asset, amount)} {asset}"


def listing_dict(row: sqlite3.Row) -> dict[str, Any]:
    asset = row["asset"] if "asset" in row.keys() else "TON"
    atomic = int(row["amount_atomic"] or 0) if "amount_atomic" in row.keys() else 0
    return {
        "id": row["id"],
        "kind": row["kind"],
        "author_id": row["author_id"],
        "title": row["title"],
        "description": row["description"],
        "asset": asset,
        "amount_atomic": atomic,
        "price": money(asset, atomic) if atomic > 0 else "Цена не задана",
        "deadline": row["deadline"],
        "status": row["status"],
        "created_at": row["created_at"],
    }


def order_dict(row: sqlite3.Row, listing: sqlite3.Row | None = None) -> dict[str, Any]:
    item = None
    if listing is not None:
        item = {
            "id": listing["id"],
            "title": listing["title"],
            "asset": listing["asset"],
            "amount_atomic": int(listing["amount_atomic"] or 0),
            "price": money(listing["asset"], int(listing["amount_atomic"] or 0)),
        }
    return {
        "id": row["id"],
        "listing_id": row["listing_id"],
        "kind": row["kind"],
        "buyer_id": row["buyer_id"],
        "seller_id": row["seller_id"],
        "status": row["status"],
        "payment_status": row["payment_status"],
        "created_at": row["created_at"],
        "listing": item,
    }


def wallet_for(db: sqlite3.Connection) -> WalletLedger:
    return WalletLedger(db)


class ListingCreate(BaseModel):
    kind: str = Field(pattern="^(service|task)$")
    title: str = Field(min_length=3, max_length=60)
    description: str = Field(min_length=10, max_length=3000)
    asset: str = Field(pattern="^(TON|USDT)$")
    amount: str = Field(min_length=1, max_length=40)
    deadline: str = Field(default="Не указан", max_length=100)


class OrderCreate(BaseModel):
    listing_id: int = Field(gt=0)


class ChatMessageCreate(BaseModel):
    body: str = Field(min_length=1, max_length=4000)


class DemoCreditRequest(BaseModel):
    asset: str = Field(pattern="^(TON|USDT)$")
    amount: str = Field(default="25", min_length=1, max_length=40)


class WithdrawalCreate(BaseModel):
    asset: str = Field(pattern="^(TON|USDT)$")
    amount: str = Field(min_length=1, max_length=40)
    destination: str = Field(min_length=40, max_length=128)


class ReviewRequest(BaseModel):
    action: str = Field(pattern="^(approve|reject|delete)$")


class PaymentWebhookConfirm(BaseModel):
    order_id: int = Field(gt=0)
    provider_reference: str = Field(min_length=4, max_length=180)
    asset: str = Field(pattern="^(TON|USDT)$")
    amount_atomic: int = Field(gt=0)
    signature: str = Field(min_length=64, max_length=128)


def payment_link_signature(order_id: int, buyer_id: int) -> str:
    if not PAYMENT_LINK_SECRET:
        raise HTTPException(503, "Payment website link secret is not configured.")
    message = f"{int(order_id)}:{int(buyer_id)}"
    return hmac.new(
        PAYMENT_LINK_SECRET.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def payment_webhook_signature(
    order_id: int,
    provider_reference: str,
    asset: str,
    amount_atomic: int,
) -> str:
    if not PAYMENT_WEBHOOK_SECRET:
        raise HTTPException(503, "Payment webhook secret is not configured.")
    canonical = (
        f"{int(order_id)}:{provider_reference}:"
        f"{asset.upper()}:{int(amount_atomic)}"
    )
    return hmac.new(
        PAYMENT_WEBHOOK_SECRET.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "mode": "demo-ledger", "network": "TON testnet only"}


@app.get("/api/checkout/{order_id}")
async def checkout_order(
    order_id: int,
    buyer_id: int,
    signature: str,
) -> dict[str, Any]:
    expected = payment_link_signature(order_id, buyer_id)
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(403, "Invalid checkout link signature.")
    db = connect_db()
    try:
        row = db.execute(
            """
            SELECT o.id AS order_id, o.buyer_id, o.seller_id, o.status,
                   o.payment_status, l.title, l.description, l.asset, l.amount_atomic
            FROM orders o JOIN listings l ON l.id=o.listing_id
            WHERE o.id=? AND o.buyer_id=?
            """,
            (order_id, buyer_id),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Order not found.")
        if row["status"] != "in_progress":
            raise HTTPException(409, "Order is not available for payment.")
        if row["payment_status"] == "paid":
            return {"status": "already_paid", "order_id": order_id}
        return {
            "status": "pending_payment",
            "order_id": order_id,
            "buyer_id": row["buyer_id"],
            "seller_id": row["seller_id"],
            "title": row["title"],
            "description": row["description"],
            "asset": row["asset"],
            "amount_atomic": int(row["amount_atomic"]),
            "amount": from_atomic(row["asset"], int(row["amount_atomic"])),
            "currency": row["asset"],
            "payment_status": row["payment_status"],
        }
    finally:
        db.close()


@app.post("/api/payments/confirm")
async def confirm_external_payment(payload: PaymentWebhookConfirm) -> dict[str, Any]:
    """
    Server-to-server notification only.
    The payment website must call this only after its payment provider has
    cryptographically verified the provider webhook and settlement.
    A browser redirect must never call this endpoint.
    """
    expected = payment_webhook_signature(
        payload.order_id,
        payload.provider_reference,
        payload.asset,
        payload.amount_atomic,
    )
    if not hmac.compare_digest(expected, payload.signature):
        raise HTTPException(403, "Invalid payment webhook signature.")

    db = connect_db()
    try:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            "SELECT * FROM external_payment_confirmations WHERE order_id=? OR provider_reference=?",
            (payload.order_id, payload.provider_reference),
        ).fetchone()
        if existing:
            if (
                existing["order_id"] == payload.order_id
                and existing["provider_reference"] == payload.provider_reference
                and existing["asset"] == payload.asset
                and int(existing["amount_atomic"]) == payload.amount_atomic
            ):
                db.commit()
                return {"status": "already_confirmed", "order_id": payload.order_id}
            db.rollback()
            raise HTTPException(409, "Duplicate payment reference or order payment.")

        order = db.execute(
            """
            SELECT o.*, l.asset AS listing_asset, l.amount_atomic AS listing_amount
            FROM orders o JOIN listings l ON l.id=o.listing_id
            WHERE o.id=?
            """,
            (payload.order_id,),
        ).fetchone()
        if not order:
            db.rollback()
            raise HTTPException(404, "Order not found.")
        if order["status"] != "in_progress" or order["payment_status"] == "paid":
            db.rollback()
            raise HTTPException(409, "Order cannot be paid in its current state.")
        if (
            order["listing_asset"] != payload.asset
            or int(order["listing_amount"]) != payload.amount_atomic
        ):
            db.rollback()
            raise HTTPException(400, "Paid amount or asset does not match the order.")

        db.execute(
            """
            INSERT INTO external_payment_confirmations(
                order_id, provider_reference, asset, amount_atomic
            ) VALUES(?,?,?,?)
            """,
            (payload.order_id, payload.provider_reference, payload.asset, payload.amount_atomic),
        )
        db.execute(
            "UPDATE orders SET payment_status='paid', updated_at=? WHERE id=?",
            (int(time.time()), payload.order_id),
        )
        db.commit()

        bot = getattr(app.state, "bot", None)
        if bot:
            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
            for recipient in (order["buyer_id"], order["seller_id"]):
                try:
                    await bot.send_message(
                        recipient,
                        f"✅ Оплата заказа #{payload.order_id} подтверждена платёжным сервером.",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(
                                text="Открыть заказ",
                                callback_data=f"order:view:{payload.order_id}",
                            )
                        ]]),
                    )
                except Exception:
                    pass
        return {"status": "paid", "order_id": payload.order_id}
    except HTTPException:
        db.rollback()
        raise
    except sqlite3.IntegrityError:
        db.rollback()
        raise HTTPException(409, "Payment was already recorded.")
    finally:
        db.close()


@app.get("/api/me")
async def me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    db = connect_db()
    try:
        save_user(db, user)
        ledger = wallet_for(db)
        balances = {
            asset: {
                "available": money(asset, ledger.get_balance(user["id"], asset).available),
                "locked": money(asset, ledger.get_balance(user["id"], asset).locked),
                "withdrawal_pending": money(asset, ledger.get_balance(user["id"], asset).withdrawal_pending),
            }
            for asset in ("USDT", "TON")
        }
        return {
            "user": user,
            "is_moderator": is_mod(user["id"]),
            "balances": balances,
            "demo_mode": True,
            "notice": "Internal balances are DEMO credits. No real crypto is held or transferred.",
        }
    finally:
        db.close()


@app.get("/api/listings")
async def listings(kind: str = "service", user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if kind not in {"service", "task"}:
        raise HTTPException(400, "Invalid listing type.")
    db = connect_db()
    try:
        save_user(db, user)
        rows = db.execute(
            """
            SELECT * FROM listings
            WHERE kind=? AND status='approved' AND amount_atomic > 0
            ORDER BY id DESC LIMIT 100
            """,
            (kind,),
        ).fetchall()
        return {"items": [listing_dict(row) for row in rows]}
    finally:
        db.close()


@app.get("/api/my-listings")
async def my_listings(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    db = connect_db()
    try:
        rows = db.execute(
            "SELECT * FROM listings WHERE author_id=? ORDER BY id DESC LIMIT 100",
            (user["id"],),
        ).fetchall()
        return {"items": [listing_dict(row) for row in rows]}
    finally:
        db.close()


@app.post("/api/listings")
async def create_listing(payload: ListingCreate, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    try:
        amount_atomic = to_atomic(payload.asset, payload.amount)
    except WalletError as exc:
        raise HTTPException(400, str(exc))
    db = connect_db()
    try:
        save_user(db, user)
        cursor = db.execute(
            """
            INSERT INTO listings(kind, author_id, title, description, price_rub, deadline,
                                 status, created_at, asset, amount_atomic)
            VALUES(?,?,?,?,0,?,'pending',?,?,?)
            """,
            (
                payload.kind, user["id"], payload.title.strip(), payload.description.strip(),
                payload.deadline.strip() or "Не указан", int(time.time()),
                payload.asset, amount_atomic,
            ),
        )
        db.commit()
        bot = getattr(app.state, "bot", None)
        if bot:
            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
            mod_markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Открыть на проверку", callback_data=f"mod:open:{cursor.lastrowid}")
            ]])
            for moderator_id in MODERATOR_IDS:
                try:
                    await bot.send_message(
                        moderator_id,
                        f"🆕 Новое объявление #{cursor.lastrowid}: {payload.title} · {payload.amount} {payload.asset}",
                        reply_markup=mod_markup,
                    )
                except Exception:
                    pass
        return {"id": cursor.lastrowid, "status": "pending", "message": "Отправлено на проверку модераторам."}
    finally:
        db.close()


@app.post("/api/listings/{listing_id}/remove")
async def remove_listing(listing_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    db = connect_db()
    try:
        result = db.execute(
            "UPDATE listings SET status='deleted' WHERE id=? AND author_id=? AND status IN ('pending','approved')",
            (listing_id, user["id"]),
        )
        db.commit()
        if result.rowcount != 1:
            raise HTTPException(404, "Объявление нельзя снять или оно не найдено.")
        return {"status": "removed"}
    finally:
        db.close()


@app.get("/api/orders")
async def my_orders(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    db = connect_db()
    try:
        rows = db.execute(
            """
            SELECT o.*, l.title, l.asset, l.amount_atomic
            FROM orders o JOIN listings l ON l.id=o.listing_id
            WHERE (o.buyer_id=? OR o.seller_id=?)
              AND o.id NOT IN (SELECT order_id FROM hidden_orders WHERE user_id=?)
            ORDER BY o.id DESC LIMIT 100
            """,
            (user["id"], user["id"], user["id"]),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            result.append({
                "id": item["id"], "listing_id": item["listing_id"], "kind": item["kind"],
                "buyer_id": item["buyer_id"], "seller_id": item["seller_id"],
                "status": item["status"], "payment_status": item["payment_status"],
                "created_at": item["created_at"],
                "listing": {
                    "title": item["title"], "asset": item["asset"],
                    "amount_atomic": item["amount_atomic"],
                    "price": money(item["asset"], int(item["amount_atomic"] or 0)),
                },
            })
        return {"items": result}
    finally:
        db.close()


@app.post("/api/orders")
async def create_order(payload: OrderCreate, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    db = connect_db()
    try:
        save_user(db, user)
        db.execute("BEGIN IMMEDIATE")
        listing = db.execute("SELECT * FROM listings WHERE id=?", (payload.listing_id,)).fetchone()
        if not listing or listing["status"] != "approved" or int(listing["amount_atomic"] or 0) <= 0:
            db.rollback()
            raise HTTPException(404, "Объявление недоступно.")
        if listing["author_id"] == user["id"]:
            db.rollback()
            raise HTTPException(400, "Нельзя заказать собственное объявление.")
        if listing["kind"] == "service":
            buyer_id, seller_id = user["id"], listing["author_id"]
        else:
            buyer_id, seller_id = listing["author_id"], user["id"]
            update = db.execute(
                "UPDATE listings SET status='in_progress' WHERE id=? AND status='approved'",
                (payload.listing_id,),
            )
            if update.rowcount != 1:
                db.rollback()
                raise HTTPException(409, "Задание уже взял другой исполнитель.")
        cursor = db.execute(
            """
            INSERT INTO orders(listing_id, kind, buyer_id, seller_id, status, payment_status, created_at, updated_at)
            VALUES(?,?,?,?,'in_progress','pending',?,?)
            """,
            (listing["id"], listing["kind"], buyer_id, seller_id, int(time.time()), int(time.time())),
        )
        order_id = cursor.lastrowid
        db.commit()
        bot = getattr(app.state, "bot", None)
        if bot:
            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
            other_id = seller_id if user["id"] == buyer_id else buyer_id
            try:
                await bot.send_message(
                    other_id,
                    f"📦 Новый запрос по объявлению «{listing['title']}». Заказ #{order_id}. Откройте SchoolMarket для продолжения.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="Открыть заказ", callback_data=f"order:view:{order_id}")
                    ]]),
                )
            except Exception:
                pass
        return {"id": order_id, "status": "in_progress", "buyer_id": buyer_id, "seller_id": seller_id}
    except HTTPException:
        raise
    except sqlite3.Error:
        db.rollback()
        raise HTTPException(500, "Не удалось создать заказ.")
    finally:
        db.close()


def check_order_access(db: sqlite3.Connection, order_id: int, user: dict[str, Any]) -> sqlite3.Row:
    order = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not order:
        raise HTTPException(404, "Заказ не найден.")
    if user["id"] not in (order["buyer_id"], order["seller_id"]) and not is_mod(user["id"]):
        raise HTTPException(403, "Нет доступа к заказу.")
    return order


@app.get("/api/orders/{order_id}")
async def get_order(order_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    db = connect_db()
    try:
        order = check_order_access(db, order_id, user)
        listing = db.execute("SELECT * FROM listings WHERE id=?", (order["listing_id"],)).fetchone()
        return order_dict(order, listing)
    finally:
        db.close()


@app.get("/api/orders/{order_id}/messages")
async def get_messages(order_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    db = connect_db()
    try:
        check_order_access(db, order_id, user)
        messages = db.execute(
            "SELECT id, sender_id, body, message_type, source, created_at FROM app_messages "
            "WHERE order_id=? ORDER BY id ASC LIMIT 200",
            (order_id,),
        ).fetchall()
        return {"items": [dict(row) for row in messages]}
    finally:
        db.close()


@app.post("/api/orders/{order_id}/messages")
async def post_message(
    order_id: int,
    payload: ChatMessageCreate,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    body = payload.body.strip()
    if not body:
        raise HTTPException(400, "Message is empty.")
    db = connect_db()
    try:
        order = check_order_access(db, order_id, user)
        if user["id"] not in (order["buyer_id"], order["seller_id"]):
            if not db.execute(
                "SELECT 1 FROM order_moderators WHERE order_id=? AND user_id=?",
                (order_id, user["id"]),
            ).fetchone():
                raise HTTPException(403, "Moderator must join this order before writing.")
        cursor = db.execute(
            "INSERT INTO app_messages(order_id, sender_id, body, message_type, source) VALUES(?,?,?,'text','miniapp')",
            (order_id, user["id"], body),
        )
        db.commit()
        recipient = order["seller_id"] if user["id"] == order["buyer_id"] else order["buyer_id"]
        bot = getattr(app.state, "bot", None)
        if bot:
            try:
                await bot.send_message(recipient, f"💬 Новое сообщение в заказе #{order_id} из Mini App:\\n{body[:800]}")
            except Exception:
                pass
        return {"id": cursor.lastrowid, "sender_id": user["id"], "body": body, "source": "miniapp"}
    finally:
        db.close()


@app.post("/api/orders/{order_id}/actions/{action}")
async def order_action(
    order_id: int,
    action: str,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, str]:
    db = connect_db()
    try:
        order = check_order_access(db, order_id, user)
        uid = user["id"]
        participant = uid in (order["buyer_id"], order["seller_id"])
        if not participant:
            raise HTTPException(403, "Only order participants can change this order.")
        ledger = wallet_for(db)

        if action == "pay-demo":
            if uid != order["buyer_id"] or order["status"] != "in_progress":
                raise HTTPException(409, "This order cannot be paid in its current state.")
            if order["payment_status"] == "demo_escrow":
                return {"status": "already_paid_demo"}
            listing = db.execute(
                "SELECT asset, amount_atomic FROM listings WHERE id=?",
                (order["listing_id"],),
            ).fetchone()
            if not listing or int(listing["amount_atomic"] or 0) <= 0:
                raise HTTPException(400, "Listing has no valid crypto price.")
            try:
                ledger.hold_for_order(
                    order_id,
                    order["buyer_id"],
                    order["seller_id"],
                    listing["asset"],
                    from_atomic(listing["asset"], int(listing["amount_atomic"])),
                )
            except WalletError as exc:
                raise HTTPException(400, str(exc))
            db.execute(
                "UPDATE orders SET payment_status='demo_escrow', updated_at=? WHERE id=?",
                (int(time.time()), order_id),
            )

        elif action == "ready":
            if uid != order["seller_id"] or order["status"] != "in_progress":
                raise HTTPException(409, "Only the assigned seller can submit this order.")
            if order["payment_status"] != "demo_escrow":
                raise HTTPException(409, "Buyer must reserve demo balance before work can be submitted.")
            db.execute(
                "UPDATE orders SET status='awaiting_review', updated_at=? WHERE id=?",
                (int(time.time()), order_id),
            )

        elif action == "complete":
            if uid != order["buyer_id"] or order["status"] != "awaiting_review":
                raise HTTPException(409, "Only the buyer can approve a submitted order.")
            if order["payment_status"] != "demo_escrow":
                raise HTTPException(409, "There is no reserved demo balance for this order.")
            try:
                ledger.settle_order(order_id)
            except WalletError as exc:
                raise HTTPException(400, str(exc))
            db.execute(
                "UPDATE orders SET status='completed', payment_status='demo_settled', updated_at=? WHERE id=?",
                (int(time.time()), order_id),
            )
            if order["kind"] == "task":
                db.execute("UPDATE listings SET status='completed' WHERE id=?", (order["listing_id"],))

        elif action == "cancel":
            if order["status"] not in ("in_progress", "awaiting_review"):
                raise HTTPException(409, "This order can no longer be cancelled.")
            hold = db.execute(
                "SELECT status FROM wallet_order_holds WHERE order_id=?",
                (order_id,),
            ).fetchone()
            if hold and hold["status"] == "held":
                try:
                    ledger.refund_order(order_id)
                except WalletError as exc:
                    raise HTTPException(400, str(exc))
                db.execute(
                    "UPDATE orders SET payment_status='demo_refunded' WHERE id=?",
                    (order_id,),
                )
            db.execute(
                "UPDATE orders SET status='cancelled', updated_at=? WHERE id=?",
                (int(time.time()), order_id),
            )
            if order["kind"] == "task":
                db.execute(
                    "UPDATE listings SET status='approved' WHERE id=? AND status='in_progress'",
                    (order["listing_id"],),
                )

        elif action == "hide":
            if order["status"] not in ("completed", "cancelled"):
                raise HTTPException(409, "Only completed or cancelled orders can be hidden.")
            db.execute(
                "INSERT OR IGNORE INTO hidden_orders(order_id, user_id, hidden_at) VALUES(?,?,?)",
                (order_id, uid, int(time.time())),
            )

        else:
            raise HTTPException(404, "Unknown order action.")

        db.commit()
        bot = getattr(app.state, "bot", None)
        if bot and action in {"pay-demo", "ready", "complete", "cancel"}:
            other_id = order["seller_id"] if uid == order["buyer_id"] else order["buyer_id"]
            try:
                await bot.send_message(other_id, f"📦 Изменился статус заказа #{order_id}: {action}. Откройте SchoolMarket.")
            except Exception:
                pass
        return {"status": "ok", "action": action}
    except HTTPException:
        db.rollback()
        raise
    finally:
        db.close()


@app.get("/api/wallet")
async def wallet_info(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    db = connect_db()
    try:
        ledger = wallet_for(db)
        result = {}
        for asset in ("USDT", "TON"):
            balance = ledger.get_balance(user["id"], asset)
            result[asset] = {
                "available_atomic": balance.available,
                "available": from_atomic(asset, balance.available),
                "locked": from_atomic(asset, balance.locked),
                "withdrawal_pending": from_atomic(asset, balance.withdrawal_pending),
            }
        txs = ledger.list_user_transactions(user["id"])
        transactions = [
            {
                "id": row["id"], "kind": row["kind"], "reference": row["reference"],
                "asset": row["asset"], "delta": from_atomic(row["asset"], row["delta_atomic"]),
                "created_at": row["created_at"], "metadata": row["metadata"],
            }
            for row in txs
        ]
        return {
            "mode": "demo",
            "balances": result,
            "transactions": transactions,
            "demo_credit_available": DEMO_WALLET_MODE and user["id"] in ADMIN_IDS,
            "warning": "Это демонстрационный внутренний баланс. Реальные криптоактивы не принимаются и не хранятся.",
        }
    finally:
        db.close()


@app.post("/api/wallet/demo-credit")
async def demo_credit(
    payload: DemoCreditRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, str]:
    if not DEMO_WALLET_MODE or user["id"] not in ADMIN_IDS:
        raise HTTPException(403, "Demo credits are disabled for this account.")
    db = connect_db()
    try:
        ledger = wallet_for(db)
        ledger.demo_credit(user["id"], payload.asset, payload.amount)
        return {"status": "credited_demo_only"}
    except WalletError as exc:
        raise HTTPException(400, str(exc))
    finally:
        db.close()


@app.post("/api/wallet/withdrawals")
async def create_withdrawal(
    payload: WithdrawalCreate,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    db = connect_db()
    try:
        ledger = wallet_for(db)
        try:
            withdrawal_id = ledger.request_withdrawal(
                user["id"], payload.asset, payload.amount, payload.destination
            )
        except WalletError as exc:
            raise HTTPException(400, str(exc))
        return {
            "id": withdrawal_id,
            "status": "pending_review",
            "message": "Тестовая заявка записана. Реальный перевод не отправляется.",
        }
    finally:
        db.close()


@app.get("/api/mod/queue")
async def moderation_queue(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if not is_mod(user["id"]):
        raise HTTPException(403, "Moderator access required.")
    db = connect_db()
    try:
        rows = db.execute("SELECT * FROM listings WHERE status='pending' ORDER BY id ASC LIMIT 100").fetchall()
        return {"items": [listing_dict(row) for row in rows]}
    finally:
        db.close()


@app.post("/api/mod/listings/{listing_id}/review")
async def review_listing(
    listing_id: int,
    payload: ReviewRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, str]:
    if not is_mod(user["id"]):
        raise HTTPException(403, "Moderator access required.")
    status = {"approve": "approved", "reject": "rejected", "delete": "deleted"}[payload.action]
    db = connect_db()
    try:
        result = db.execute(
            "UPDATE listings SET status=?, reviewed_by=? WHERE id=? AND status IN ('pending','approved')",
            (status, user["id"], listing_id),
        )
        db.commit()
        if result.rowcount != 1:
            raise HTTPException(404, "Listing not found or already processed.")
        return {"status": status}
    finally:
        db.close()


@app.post("/api/mod/withdrawals/{withdrawal_id}/reject")
async def reject_withdrawal(
    withdrawal_id: int,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, str]:
    if not is_mod(user["id"]):
        raise HTTPException(403, "Moderator access required.")
    db = connect_db()
    try:
        try:
            wallet_for(db).reject_withdrawal(withdrawal_id, user["id"])
        except WalletError as exc:
            raise HTTPException(400, str(exc))
        return {"status": "rejected"}
    finally:
        db.close()


@app.get("/api/mod/withdrawals")
async def moderation_withdrawals(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if not is_mod(user["id"]):
        raise HTTPException(403, "Moderator access required.")
    db = connect_db()
    try:
        rows = wallet_for(db).list_pending_withdrawals()
        return {"items": [
            {
                "id": row["id"], "user_id": row["user_id"], "asset": row["asset"],
                "amount": from_atomic(row["asset"], row["amount_atomic"]),
                "destination": row["destination"], "status": row["status"],
            }
            for row in rows
        ]}
    finally:
        db.close()
