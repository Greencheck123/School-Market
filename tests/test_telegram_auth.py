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


if __name__ == "__main__":
    unittest.main()
