from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Iterable


ASSET_DECIMALS = {"TON": 9, "USDT": 6}
PLATFORM_FEE_BPS = 500


class WalletError(ValueError):
    """Raised when a ledger operation violates a wallet invariant."""


@dataclass(frozen=True)
class Balance:
    available: int
    locked: int
    withdrawal_pending: int


def to_atomic(asset: str, amount: str | int | Decimal) -> int:
    asset = asset.upper()
    decimals = ASSET_DECIMALS.get(asset)
    if decimals is None:
        raise WalletError(f"Unsupported asset: {asset}")
    try:
        value = Decimal(str(amount))
    except (InvalidOperation, ValueError) as exc:
        raise WalletError("Invalid amount") from exc
    if not value.is_finite() or value <= 0:
        raise WalletError("Amount must be greater than zero")
    scaled = value * (10 ** decimals)
    if scaled != scaled.to_integral_value():
        raise WalletError(f"{asset} supports at most {decimals} decimal places")
    return int(scaled)


def from_atomic(asset: str, amount: int) -> str:
    decimals = ASSET_DECIMALS.get(asset.upper())
    if decimals is None:
        raise WalletError(f"Unsupported asset: {asset}")
    value = Decimal(int(amount)) / (10 ** decimals)
    return f"{value:.{decimals}f}".rstrip("0").rstrip(".") or "0"


class WalletLedger:
    """
    Append-only internal ledger for a DEMO environment.

    This module has no blockchain listener, no real deposit crediting,
    no private keys and no transaction signer. Live custody must be
    implemented only by a properly authorised operator and audited service.
    """

    def __init__(self, connection: sqlite3.Connection):
        self.db = connection
        self.db.row_factory = sqlite3.Row
        self.init_schema()

    def init_schema(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS wallet_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                reference TEXT NOT NULL UNIQUE,
                idempotency_key TEXT NOT NULL UNIQUE,
                metadata TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL DEFAULT (unixepoch())
            );

            CREATE TABLE IF NOT EXISTS wallet_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                transaction_id INTEGER NOT NULL REFERENCES wallet_transactions(id),
                account_code TEXT NOT NULL,
                asset TEXT NOT NULL CHECK(asset IN ('TON', 'USDT')),
                delta_atomic INTEGER NOT NULL CHECK(delta_atomic != 0),
                created_at INTEGER NOT NULL DEFAULT (unixepoch())
            );

            CREATE INDEX IF NOT EXISTS idx_wallet_entries_account_asset
                ON wallet_entries(account_code, asset);

            CREATE TABLE IF NOT EXISTS wallet_deposit_intents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                deposit_ref TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                asset TEXT NOT NULL CHECK(asset IN ('TON', 'USDT')),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'credited', 'expired', 'cancelled')),
                created_at INTEGER NOT NULL DEFAULT (unixepoch())
            );

            CREATE TABLE IF NOT EXISTS wallet_withdrawals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                asset TEXT NOT NULL CHECK(asset IN ('TON', 'USDT')),
                amount_atomic INTEGER NOT NULL CHECK(amount_atomic > 0),
                destination TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'approved', 'sent', 'rejected', 'cancelled')),
                idempotency_key TEXT NOT NULL UNIQUE,
                chain_tx_hash TEXT UNIQUE,
                created_at INTEGER NOT NULL DEFAULT (unixepoch()),
                processed_at INTEGER
            );

            CREATE TABLE IF NOT EXISTS wallet_order_holds (
                order_id INTEGER PRIMARY KEY,
                buyer_id INTEGER NOT NULL,
                seller_id INTEGER NOT NULL,
                asset TEXT NOT NULL CHECK(asset IN ('TON', 'USDT')),
                amount_atomic INTEGER NOT NULL CHECK(amount_atomic > 0),
                fee_atomic INTEGER NOT NULL CHECK(fee_atomic >= 0),
                status TEXT NOT NULL DEFAULT 'held'
                    CHECK(status IN ('held', 'settled', 'refunded'))
            );
            """
        )
        self.db.commit()

    @staticmethod
    def account(user_id: int, bucket: str = "available") -> str:
        return f"user:{int(user_id)}:{bucket}"

    def _balance(self, account_code: str, asset: str) -> int:
        row = self.db.execute(
            "SELECT COALESCE(SUM(delta_atomic), 0) AS balance "
            "FROM wallet_entries WHERE account_code=? AND asset=?",
            (account_code, asset),
        ).fetchone()
        return int(row["balance"])

    def get_balance(self, user_id: int, asset: str) -> Balance:
        asset = asset.upper()
        if asset not in ASSET_DECIMALS:
            raise WalletError(f"Unsupported asset: {asset}")
        return Balance(
            available=self._balance(self.account(user_id, "available"), asset),
            locked=self._balance(self.account(user_id, "locked"), asset),
            withdrawal_pending=self._balance(self.account(user_id, "withdrawal_pending"), asset),
        )

    def _post(
        self,
        *,
        kind: str,
        reference: str,
        idempotency_key: str,
        entries: Iterable[tuple[str, str, int]],
        metadata: str = "",
    ) -> int:
        rows = list(entries)
        totals: dict[str, int] = {}
        for account, asset, delta in rows:
            asset = asset.upper()
            if asset not in ASSET_DECIMALS:
                raise WalletError(f"Unsupported asset: {asset}")
            if not isinstance(delta, int) or delta == 0:
                raise WalletError("Ledger deltas must be non-zero integers")
            totals[asset] = totals.get(asset, 0) + delta
        if not rows or any(total != 0 for total in totals.values()):
            raise WalletError("Every journal transaction must balance to zero per asset")

        existing = self.db.execute(
            "SELECT id FROM wallet_transactions WHERE idempotency_key=? OR reference=?",
            (idempotency_key, reference),
        ).fetchone()
        if existing:
            return int(existing["id"])

        with self.db:
            cursor = self.db.execute(
                "INSERT INTO wallet_transactions(kind, reference, idempotency_key, metadata) "
                "VALUES(?,?,?,?)",
                (kind, reference, idempotency_key, metadata),
            )
            tx_id = int(cursor.lastrowid)
            self.db.executemany(
                "INSERT INTO wallet_entries(transaction_id, account_code, asset, delta_atomic) "
                "VALUES(?,?,?,?)",
                [(tx_id, account, asset.upper(), delta) for account, asset, delta in rows],
            )
        return tx_id

    def demo_credit(self, user_id: int, asset: str, amount: str | int) -> int:
        """Test-only issuance. Never expose this to normal users or production."""
        asset = asset.upper()
        amount_atomic = to_atomic(asset, amount)
        reference = f"demo-credit:{uuid.uuid4()}"
        return self._post(
            kind="demo_credit",
            reference=reference,
            idempotency_key=reference,
            entries=[
                (self.account(user_id), asset, amount_atomic),
                (f"system:demo-issuance:{asset}", asset, -amount_atomic),
            ],
            metadata="DEMO ONLY — no blockchain funds were received",
        )

    def create_deposit_intent(self, user_id: int, asset: str) -> tuple[str, int]:
        """Create a placeholder; it does not credit a balance or provide a live address."""
        asset = asset.upper()
        if asset not in ASSET_DECIMALS:
            raise WalletError(f"Unsupported asset: {asset}")
        ref = str(uuid.uuid4())
        with self.db:
            self.db.execute(
                "INSERT INTO wallet_deposit_intents(deposit_ref, user_id, asset) VALUES(?,?,?)",
                (ref, int(user_id), asset),
            )
        return ref, 0

    def hold_for_order(self, order_id: int, buyer_id: int, seller_id: int, asset: str, amount: str | int) -> int:
        asset = asset.upper()
        amount_atomic = to_atomic(asset, amount)
        existing = self.db.execute(
            "SELECT status FROM wallet_order_holds WHERE order_id=?",
            (int(order_id),),
        ).fetchone()
        if existing:
            if existing["status"] == "held":
                return 0
            raise WalletError("This order already has a closed wallet hold")

        if self._balance(self.account(buyer_id), asset) < amount_atomic:
            raise WalletError("Insufficient available balance")

        fee_atomic = (amount_atomic * PLATFORM_FEE_BPS) // 10_000
        tx_id = self._post(
            kind="order_hold",
            reference=f"order-hold:{order_id}",
            idempotency_key=f"order-hold:{order_id}",
            entries=[
                (self.account(buyer_id), asset, -amount_atomic),
                (f"escrow:order:{order_id}", asset, amount_atomic),
            ],
        )
        with self.db:
            self.db.execute(
                "INSERT INTO wallet_order_holds(order_id, buyer_id, seller_id, asset, amount_atomic, fee_atomic) "
                "VALUES(?,?,?,?,?,?)",
                (order_id, buyer_id, seller_id, asset, amount_atomic, fee_atomic),
            )
        return tx_id

    def settle_order(self, order_id: int) -> int:
        hold = self.db.execute(
            "SELECT * FROM wallet_order_holds WHERE order_id=?",
            (int(order_id),),
        ).fetchone()
        if not hold:
            raise WalletError("No wallet hold exists for this order")
        if hold["status"] == "settled":
            return 0
        if hold["status"] != "held":
            raise WalletError("Order hold is not active")
        amount = int(hold["amount_atomic"])
        fee = int(hold["fee_atomic"])
        seller_amount = amount - fee
        asset = hold["asset"]
        tx_id = self._post(
            kind="order_settlement",
            reference=f"order-settlement:{order_id}",
            idempotency_key=f"order-settlement:{order_id}",
            entries=[
                (f"escrow:order:{order_id}", asset, -amount),
                (self.account(hold["seller_id"]), asset, seller_amount),
                ("platform:fees:available", asset, fee),
            ],
        )
        with self.db:
            self.db.execute(
                "UPDATE wallet_order_holds SET status='settled' WHERE order_id=? AND status='held'",
                (order_id,),
            )
        return tx_id

    def refund_order(self, order_id: int) -> int:
        hold = self.db.execute(
            "SELECT * FROM wallet_order_holds WHERE order_id=?",
            (int(order_id),),
        ).fetchone()
        if not hold:
            raise WalletError("No wallet hold exists for this order")
        if hold["status"] == "refunded":
            return 0
        if hold["status"] != "held":
            raise WalletError("Only active order holds can be refunded")
        amount = int(hold["amount_atomic"])
        asset = hold["asset"]
        tx_id = self._post(
            kind="order_refund",
            reference=f"order-refund:{order_id}",
            idempotency_key=f"order-refund:{order_id}",
            entries=[
                (f"escrow:order:{order_id}", asset, -amount),
                (self.account(hold["buyer_id"]), asset, amount),
            ],
        )
        with self.db:
            self.db.execute(
                "UPDATE wallet_order_holds SET status='refunded' WHERE order_id=? AND status='held'",
                (order_id,),
            )
        return tx_id

    def request_withdrawal(self, user_id: int, asset: str, amount: str | int, destination: str) -> int:
        asset = asset.upper()
        amount_atomic = to_atomic(asset, amount)
        destination = destination.strip()
        if not 40 <= len(destination) <= 128:
            raise WalletError("Wallet address length is invalid")
        if self._balance(self.account(user_id), asset) < amount_atomic:
            raise WalletError("Insufficient available balance")
        key = str(uuid.uuid4())
        with self.db:
            cur = self.db.execute(
                "INSERT INTO wallet_withdrawals(user_id, asset, amount_atomic, destination, idempotency_key) "
                "VALUES(?,?,?,?,?)",
                (user_id, asset, amount_atomic, destination, key),
            )
            withdrawal_id = int(cur.lastrowid)
        self._post(
            kind="withdrawal_request",
            reference=f"withdrawal-request:{withdrawal_id}",
            idempotency_key=f"withdrawal-request:{withdrawal_id}",
            entries=[
                (self.account(user_id), asset, -amount_atomic),
                (self.account(user_id, "withdrawal_pending"), asset, amount_atomic),
            ],
        )
        return withdrawal_id

    def reject_withdrawal(self, withdrawal_id: int, moderator_id: int) -> None:
        row = self.db.execute(
            "SELECT * FROM wallet_withdrawals WHERE id=?",
            (int(withdrawal_id),),
        ).fetchone()
        if not row:
            raise WalletError("Withdrawal not found")
        if row["status"] != "pending":
            raise WalletError("Withdrawal is not pending")
        amount = int(row["amount_atomic"])
        asset = row["asset"]
        self._post(
            kind="withdrawal_rejected",
            reference=f"withdrawal-rejected:{withdrawal_id}",
            idempotency_key=f"withdrawal-rejected:{withdrawal_id}",
            entries=[
                (self.account(row["user_id"], "withdrawal_pending"), asset, -amount),
                (self.account(row["user_id"]), asset, amount),
            ],
            metadata=f"Rejected by moderator {moderator_id}",
        )
        with self.db:
            self.db.execute(
                "UPDATE wallet_withdrawals SET status='rejected', processed_at=unixepoch() WHERE id=? AND status='pending'",
                (withdrawal_id,),
            )

    def list_user_transactions(self, user_id: int, limit: int = 20) -> list[sqlite3.Row]:
        return self.db.execute(
            """
            SELECT t.id, t.kind, t.reference, t.metadata, t.created_at,
                   e.asset, e.delta_atomic, e.account_code
            FROM wallet_transactions t
            JOIN wallet_entries e ON e.transaction_id=t.id
            WHERE e.account_code IN (?, ?, ?)
            ORDER BY t.id DESC LIMIT ?
            """,
            (
                self.account(user_id),
                self.account(user_id, "locked"),
                self.account(user_id, "withdrawal_pending"),
                max(1, min(int(limit), 100)),
            ),
        ).fetchall()

    def list_pending_withdrawals(self, limit: int = 30) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM wallet_withdrawals WHERE status='pending' ORDER BY id ASC LIMIT ?",
            (max(1, min(int(limit), 100)),),
        ).fetchall()
