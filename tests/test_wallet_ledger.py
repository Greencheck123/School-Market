from __future__ import annotations

import sqlite3
import unittest

from wallet_ledger import WalletError, WalletLedger


class WalletLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.wallet = WalletLedger(self.db)

    def tearDown(self) -> None:
        self.db.close()

    def test_order_settlement_splits_95_5(self) -> None:
        self.wallet.demo_credit(101, "USDT", "10")
        self.wallet.hold_for_order(501, 101, 202, "USDT", "2")
        buyer = self.wallet.get_balance(101, "USDT")
        self.assertEqual(buyer.available, 8_000_000)
        self.assertEqual(buyer.locked, 0)
        seller_before = self.wallet.get_balance(202, "USDT").available
        self.assertEqual(seller_before, 0)

        self.wallet.settle_order(501)

        seller_after = self.wallet.get_balance(202, "USDT").available
        self.assertEqual(seller_after, 1_900_000)
        platform_fee = self.wallet._balance("platform:fees:available", "USDT")
        self.assertEqual(platform_fee, 100_000)
        self.assertEqual(self.wallet._balance("escrow:order:501", "USDT"), 0)

    def test_order_refund_returns_reserved_amount(self) -> None:
        self.wallet.demo_credit(101, "TON", "3")
        self.wallet.hold_for_order(502, 101, 202, "TON", "1.25")
        self.assertEqual(self.wallet.get_balance(101, "TON").available, 1_750_000_000)
        self.wallet.refund_order(502)
        self.assertEqual(self.wallet.get_balance(101, "TON").available, 3_000_000_000)
        self.assertEqual(self.wallet._balance("escrow:order:502", "TON"), 0)

    def test_cannot_spend_more_than_available(self) -> None:
        self.wallet.demo_credit(101, "USDT", "1")
        with self.assertRaises(WalletError):
            self.wallet.hold_for_order(503, 101, 202, "USDT", "1.01")

    def test_withdrawal_request_and_rejection_restore_balance(self) -> None:
        self.wallet.demo_credit(101, "USDT", "5")
        withdrawal_id = self.wallet.request_withdrawal(
            101, "USDT", "2", "EQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAM9c"
        )
        balance = self.wallet.get_balance(101, "USDT")
        self.assertEqual(balance.available, 3_000_000)
        self.assertEqual(balance.withdrawal_pending, 2_000_000)
        self.wallet.reject_withdrawal(withdrawal_id, moderator_id=999)
        balance = self.wallet.get_balance(101, "USDT")
        self.assertEqual(balance.available, 5_000_000)
        self.assertEqual(balance.withdrawal_pending, 0)

    def test_asset_precision_is_enforced(self) -> None:
        with self.assertRaises(WalletError):
            self.wallet.demo_credit(101, "USDT", "0.0000001")
        with self.assertRaises(WalletError):
            self.wallet.demo_credit(101, "TON", "0.0000000001")

    def test_ledger_transactions_balance_by_asset(self) -> None:
        self.wallet.demo_credit(101, "USDT", "10")
        rows = self.db.execute(
            """
            SELECT t.id, e.asset, SUM(e.delta_atomic) AS total
            FROM wallet_transactions t
            JOIN wallet_entries e ON e.transaction_id=t.id
            GROUP BY t.id, e.asset
            """
        ).fetchall()
        self.assertTrue(rows)
        self.assertTrue(all(row["total"] == 0 for row in rows))


if __name__ == "__main__":
    unittest.main()
