from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

import api


class PaymentWebsiteFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_db_path = api.DATABASE_PATH
        self.original_link_secret = api.PAYMENT_LINK_SECRET
        self.original_webhook_secret = api.PAYMENT_WEBHOOK_SECRET
        api.DATABASE_PATH = str(Path(self.temp_dir.name) / "payment-test.db")
        api.PAYMENT_LINK_SECRET = "unit-test-link-secret"
        api.PAYMENT_WEBHOOK_SECRET = "unit-test-webhook-secret"

        db = api.connect_db()
        db.executescript(
            """
            CREATE TABLE listings (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                asset TEXT NOT NULL,
                amount_atomic INTEGER NOT NULL
            );

            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                listing_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                buyer_id INTEGER NOT NULL,
                seller_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                payment_status TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE external_payment_confirmations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL UNIQUE,
                provider_reference TEXT NOT NULL UNIQUE,
                asset TEXT NOT NULL,
                amount_atomic INTEGER NOT NULL,
                created_at INTEGER NOT NULL DEFAULT (unixepoch())
            );
            """
        )
        db.execute(
            "INSERT INTO listings(id,title,description,asset,amount_atomic) VALUES(7,?,?,?,?)",
            ("Test service", "Test description", "USDT", 5_000_000),
        )
        db.execute(
            """
            INSERT INTO orders(
                id,listing_id,kind,buyer_id,seller_id,status,payment_status,created_at,updated_at
            ) VALUES(42,7,'service',123456789,987654321,'in_progress','pending',1,1)
            """
        )
        db.commit()
        db.close()

    def tearDown(self) -> None:
        api.DATABASE_PATH = self.original_db_path
        api.PAYMENT_LINK_SECRET = self.original_link_secret
        api.PAYMENT_WEBHOOK_SECRET = self.original_webhook_secret
        self.temp_dir.cleanup()

    def test_signed_checkout_page_can_load_only_matching_order(self) -> None:
        signature = api.payment_link_signature(42, 123456789)
        result = asyncio.run(api.checkout_order(42, 123456789, signature))
        self.assertEqual(result["status"], "pending_payment")
        self.assertEqual(result["amount"], "5")
        self.assertEqual(result["asset"], "USDT")
        with self.assertRaises(HTTPException) as error:
            asyncio.run(api.checkout_order(42, 987654321, signature))
        self.assertEqual(error.exception.status_code, 403)

    def test_valid_webhook_marks_order_paid_and_is_idempotent(self) -> None:
        signature = api.payment_webhook_signature(
            42, "provider-tx-42", "USDT", 5_000_000
        )
        payload = api.PaymentWebhookConfirm(
            order_id=42,
            provider_reference="provider-tx-42",
            asset="USDT",
            amount_atomic=5_000_000,
            signature=signature,
        )
        result = asyncio.run(api.confirm_external_payment(payload))
        self.assertEqual(result["status"], "paid")

        db = api.connect_db()
        try:
            order = db.execute(
                "SELECT payment_status FROM orders WHERE id=42"
            ).fetchone()
            self.assertEqual(order["payment_status"], "paid")
        finally:
            db.close()

        duplicate = asyncio.run(api.confirm_external_payment(payload))
        self.assertEqual(duplicate["status"], "already_confirmed")

    def test_webhook_rejects_wrong_amount(self) -> None:
        signature = api.payment_webhook_signature(
            42, "provider-tx-wrong", "USDT", 4_000_000
        )
        payload = api.PaymentWebhookConfirm(
            order_id=42,
            provider_reference="provider-tx-wrong",
            asset="USDT",
            amount_atomic=4_000_000,
            signature=signature,
        )
        with self.assertRaises(HTTPException) as error:
            asyncio.run(api.confirm_external_payment(payload))
        self.assertEqual(error.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
