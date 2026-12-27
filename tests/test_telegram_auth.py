from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import unittest
from urllib.parse import urlencode

TOKEN = "schoolmarket-test-token"
os.environ["BOT_TOKEN"] = TOKEN

import api  # noqa: E402
import main as telegram_bot  # noqa: E402

# Another test module may have imported api before the BOT_TOKEN fixture was set.
api.BOT_TOKEN = TOKEN


def make_init_data(auth_date: int | None = None, user_id: int = 123456789) -> str:
    values = {
        "auth_date": str(auth_date or int(time.time())),
        "query_id": "AAExampleQuery",
        "user": json.dumps(
            {"id": user_id, "first_name": "Test", "username": "test_user"},
            separators=(",", ":"),
        ),
    }
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret_key = hmac.new(b"WebAppData", TOKEN.encode("utf-8"), hashlib.sha256).digest()
    values["hash"] = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode(values)


class TelegramInitDataTests(unittest.TestCase):
    def test_valid_init_data_returns_telegram_user(self) -> None:
        result = api.validate_init_data(make_init_data())
        self.assertEqual(result["id"], 123456789)
        self.assertEqual(result["username"], "test_user")

    def test_invalid_signature_is_rejected(self) -> None:
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            api.validate_init_data(make_init_data().replace("hash=", "hash=bad"))

    def test_expired_init_data_is_rejected(self) -> None:
        from fastapi import HTTPException
        old = int(time.time()) - 90_000
        with self.assertRaises(HTTPException):
            api.validate_init_data(make_init_data(auth_date=old))



class PaymentLinkSignatureTests(unittest.TestCase):
    def setUp(self) -> None:
        api.PAYMENT_LINK_SECRET = "test-payment-link-secret"

    def test_payment_link_signature_is_deterministic(self) -> None:
        first = api.payment_link_signature(42, 123456789)
        second = api.payment_link_signature(42, 123456789)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)

    def test_payment_link_signature_is_bound_to_buyer_and_order(self) -> None:
        first = api.payment_link_signature(42, 123456789)
        self.assertNotEqual(first, api.payment_link_signature(43, 123456789))
        self.assertNotEqual(first, api.payment_link_signature(42, 987654321))

    def test_payment_link_requires_a_configured_secret(self) -> None:
        from fastapi import HTTPException
        api.PAYMENT_LINK_SECRET = ""
        with self.assertRaises(HTTPException):
            api.payment_link_signature(42, 123456789)



class PaymentWebhookSignatureTests(unittest.TestCase):
    def setUp(self) -> None:
        api.PAYMENT_WEBHOOK_SECRET = "test-webhook-secret"

    def test_signature_is_deterministic(self) -> None:
        first = api.payment_webhook_signature(42, "provider-tx-001", "USDT", 5_000_000)
        second = api.payment_webhook_signature(42, "provider-tx-001", "USDT", 5_000_000)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)

    def test_signature_is_bound_to_transaction_and_amount(self) -> None:
        original = api.payment_webhook_signature(42, "provider-tx-001", "USDT", 5_000_000)
        self.assertNotEqual(original, api.payment_webhook_signature(42, "provider-tx-002", "USDT", 5_000_000))
        self.assertNotEqual(original, api.payment_webhook_signature(42, "provider-tx-001", "TON", 5_000_000))
        self.assertNotEqual(original, api.payment_webhook_signature(42, "provider-tx-001", "USDT", 6_000_000))

    def test_webhook_signature_requires_a_secret(self) -> None:
        from fastapi import HTTPException
        api.PAYMENT_WEBHOOK_SECRET = ""
        with self.assertRaises(HTTPException):
            api.payment_webhook_signature(42, "provider-tx-001", "USDT", 5_000_000)



class BotCheckoutUrlTests(unittest.TestCase):
    def setUp(self) -> None:
        telegram_bot.PAYMENT_SITE_URL = "https://pay.example.com/checkout"
        telegram_bot.PAYMENT_LINK_SECRET = "shared-link-secret"
        api.PAYMENT_LINK_SECRET = "shared-link-secret"

    def test_bot_url_matches_api_signature(self) -> None:
        from urllib.parse import parse_qs, urlsplit
        url = telegram_bot.build_payment_url({"id": 42, "buyer_id": 123456789})
        self.assertIsNotNone(url)
        parsed = urlsplit(url)
        query = parse_qs(parsed.query)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "pay.example.com")
        self.assertEqual(query["order_id"][0], "42")
        self.assertEqual(query["buyer_id"][0], "123456789")
        self.assertEqual(
            query["signature"][0],
            api.payment_link_signature(42, 123456789),
        )

    def test_bot_does_not_create_http_checkout_links(self) -> None:
        telegram_bot.PAYMENT_SITE_URL = "http://pay.example.com/checkout"
        self.assertIsNone(telegram_bot.build_payment_url({"id": 42, "buyer_id": 123456789}))


if __name__ == "__main__":
    unittest.main()
