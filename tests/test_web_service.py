import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

import bot2


class FakeTelegramClient:
    def __init__(self):
        self.connected = False
        self.authorized = False
        self.disconnected = None
        self.reply_handler = None
        self.requested_phones = []

    async def connect(self):
        self.connected = True
        self.disconnected = asyncio.Event()

    async def disconnect(self):
        self.connected = False
        if self.disconnected:
            self.disconnected.set()

    def is_connected(self):
        return self.connected

    async def send_code_request(self, phone):
        self.requested_phones.append(phone)
        return SimpleNamespace(phone_code_hash=f"hash-{phone}")

    async def sign_in(self, **_kwargs):
        self.authorized = True

    async def get_me(self):
        return SimpleNamespace(
            username="telegram_user",
            first_name="Telegram",
            last_name="User",
        )

    async def is_user_authorized(self):
        return self.authorized

    def on(self, *_args, **_kwargs):
        def register(handler):
            self.reply_handler = handler
            return handler

        return register

    async def run_until_disconnected(self):
        await self.disconnected.wait()


class WebServiceTests(unittest.TestCase):
    def test_new_session_ids_use_phone_and_random_suffix(self):
        session_id = bot2.generate_session_id("+63 936-982-1643")

        self.assertRegex(session_id, r"^639369821643_[0-9a-f]{16}$")

    def test_migrates_legacy_session_into_sessions_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            data_directory = Path(directory)
            sessions_directory = data_directory / "sessions"
            accounts_path = data_directory / "accounts.json"
            legacy_session = data_directory / "acc1.session"
            legacy_journal = data_directory / "acc1.session-journal"
            legacy_session.write_bytes(b"session data")
            legacy_journal.write_bytes(b"journal data")
            accounts = [
                {"id": "legacy-1", "session": "acc1", "phone": "+639369821643"}
            ]
            bot2.save_accounts(accounts_path, accounts)

            with (
                patch.object(bot2, "DATA_DIR", data_directory),
                patch.object(bot2, "SESSIONS_DIR", sessions_directory),
            ):
                migrated = bot2.migrate_legacy_sessions(accounts, accounts_path)

            session_id = migrated[0]["session"]
            self.assertRegex(session_id, r"^639369821643_[0-9a-f]{16}$")
            self.assertEqual(
                (sessions_directory / f"{session_id}.session").read_bytes(),
                b"session data",
            )
            self.assertEqual(
                (sessions_directory / f"{session_id}.session-journal").read_bytes(),
                b"journal data",
            )
            self.assertFalse(legacy_session.exists())
            self.assertFalse(legacy_journal.exists())
            saved_accounts = json.loads(accounts_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_accounts[0]["session"], session_id)

    def test_sender_label_uses_available_sender_identity(self):
        self.assertEqual(
            asyncio.run(
                bot2.sender_label(
                    SimpleNamespace(
                        sender=SimpleNamespace(username="code_user", first_name="Code")
                    )
                )
            ),
            "@code_user",
        )
        self.assertEqual(
            asyncio.run(
                bot2.sender_label(
                    SimpleNamespace(
                        sender=SimpleNamespace(first_name="Mai", last_name="Nguyen")
                    )
                )
            ),
            "Mai Nguyen",
        )
        self.assertIsNone(asyncio.run(bot2.sender_label(SimpleNamespace())))

        class SenderLookupEvent:
            sender = None

            async def get_sender(self):
                return SimpleNamespace(username="resolved_user")

        self.assertEqual(
            asyncio.run(bot2.sender_label(SenderLookupEvent())),
            "@resolved_user",
        )

    def test_phone_validation_message_is_vietnamese(self):
        self.assertEqual(bot2.normalize_phone("+84 901-234-567"), "+84901234567")
        self.assertEqual(bot2.normalize_phone("+63 936-982-1643"), "+639369821643")
        with self.assertRaisesRegex(ValueError, "Việt Nam cần có 9 chữ số"):
            bot2.normalize_phone("+84 79 9199 91")
        with self.assertRaisesRegex(ValueError, "Philippines cần có 10 chữ số"):
            bot2.normalize_phone("+63 917 123 456")
        with self.assertRaisesRegex(
            ValueError, "Vui lòng nhập số điện thoại quốc tế"
        ):
            bot2.normalize_phone("84901234567")

    def test_authentication_error_message_distinguishes_network_errors(self):
        self.assertIn(
            "Không thể kết nối tới máy chủ Telegram",
            bot2.authentication_error_message(ConnectionError("failed")),
        )
        self.assertIn(
            "quá thời gian",
            bot2.authentication_error_message(TimeoutError("timed out")),
        )
        self.assertIn(
            "Lỗi mạng khi kết nối tới máy chủ Telegram",
            bot2.authentication_error_message(
                OSError("Network is unreachable")
            ),
        )
        self.assertIn(
            "TELEGRAM_API_ID",
            bot2.authentication_error_message(
                type("ApiIdInvalidError", (Exception,), {})()
            ),
        )
        self.assertEqual(
            bot2.authentication_error_message(ValueError("unknown")),
            "Không thể xác thực với Telegram. Vui lòng kiểm tra thông tin và thử lại.",
        )

    def test_new_client_does_not_force_ipv6(self):
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(bot2, "SESSIONS_DIR", Path(directory) / "sessions"),
                patch.object(bot2, "TelegramClient") as client_cls,
            ):
                manager = bot2.AccountManager(
                    12345, "a" * 32, lambda *_: None, lambda *_: None
                )
                try:
                    manager._new_client("test_session")
                finally:
                    manager.loop.call_soon_threadsafe(manager.loop.stop)
                    manager.thread.join(5)
                client_cls.assert_called_once_with(
                    str(Path(directory) / "sessions" / "test_session"),
                    12345,
                    "a" * 32,
                )

    def test_session_token_rejects_tampering(self):
        token = bot2.encode_session("x" * 32, "csrf-value")

        self.assertEqual(
            bot2.decode_session("x" * 32, token)["csrf"],
            "csrf-value",
        )
        self.assertIsNone(bot2.decode_session("y" * 32, token))
        self.assertIsNone(bot2.decode_session("x" * 32, token + "bad"))

    def test_login_crud_csrf_and_per_account_isolation(self):
        clients = {}

        def account_session_id(account_id):
            accounts = json.loads(bot2.ACCOUNTS_FILE.read_text(encoding="utf-8"))
            return next(item["session"] for item in accounts if item["id"] == account_id)

        def create_client(_manager, session_id):
            clients[session_id] = FakeTelegramClient()
            session_file = bot2.SESSIONS_DIR / f"{session_id}.session"
            session_file.parent.mkdir(parents=True, exist_ok=True)
            session_file.touch()
            return clients[session_id]

        environment = {
            "TELEGRAM_API_ID": "12345",
            "TELEGRAM_API_HASH": "a" * 32,
            "WEB_PASSWORD": "correct horse battery staple",
            "SESSION_SECRET": "s" * 48,
        }
        with tempfile.TemporaryDirectory() as directory:
            sessions_directory = Path(directory) / "sessions"
            with (
                patch.object(bot2, "ACCOUNTS_FILE", Path(directory) / "accounts.json"),
                patch.object(bot2, "STATS_FILE", Path(directory) / "message_stats.json"),
                patch.object(bot2, "SESSIONS_DIR", sessions_directory),
                patch.object(bot2.AccountManager, "_new_client", create_client),
                patch.dict(os.environ, environment),
                patch.object(bot2.random, "randint", return_value=0),
            ):
                bot2.save_accounts(bot2.ACCOUNTS_FILE, [])
                with TestClient(bot2.app, base_url="https://testserver") as web:
                    self.assertEqual(web.get("/healthz").status_code, 200)
                    self.assertEqual(web.get("/api/accounts").status_code, 401)
                    self.assertEqual(
                        web.post("/api/login", json={"password": "wrong"}).status_code,
                        401,
                    )

                    login = web.post(
                        "/api/login",
                        json={"password": environment["WEB_PASSWORD"]},
                    )
                    self.assertEqual(login.status_code, 200)
                    headers = {"X-CSRF-Token": login.json()["csrf_token"]}
                    invalid_phone = web.post(
                        "/api/accounts",
                        json={"phone": "84901234567"},
                        headers=headers,
                    )
                    self.assertEqual(invalid_phone.status_code, 422)
                    self.assertEqual(
                        invalid_phone.json()["detail"],
                        "Vui lòng nhập số điện thoại quốc tế, ví dụ +84901234567.",
                    )
                    invalid_length = web.post(
                        "/api/accounts",
                        json={"phone": "+8479919991"},
                        headers=headers,
                    )
                    self.assertEqual(invalid_length.status_code, 422)
                    self.assertIn(
                        "Việt Nam cần có 9 chữ số",
                        invalid_length.json()["detail"],
                    )
                    self.assertEqual(
                        web.post(
                            "/api/accounts",
                            json={"phone": "+84901234567"},
                        ).status_code,
                        403,
                    )

                    first = web.post(
                        "/api/accounts",
                        json={"phone": "+84901234567"},
                        headers=headers,
                    )
                    second = web.post(
                        "/api/accounts",
                        json={"phone": "+84987654321"},
                        headers=headers,
                    )
                    self.assertEqual(first.status_code, 202)
                    self.assertEqual(second.status_code, 202)
                    first_id = first.json()["attempt_id"]
                    second_id = second.json()["attempt_id"]
                    first_retry = web.post(
                        "/api/accounts",
                        json={"phone": "+84901234567"},
                        headers=headers,
                    )
                    self.assertEqual(first_retry.status_code, 202)
                    self.assertEqual(first_retry.json()["attempt_id"], first_id)
                    self.assertTrue(first_retry.json()["resumed"])
                    first_session_id = next(
                        session_id
                        for session_id in clients
                        if session_id.startswith("84901234567_")
                    )
                    first_operation = web.app.state.pending_operations[first_id]
                    early_resend = web.post(
                        f"/api/auth/{first_id}/resend", headers=headers
                    )
                    self.assertEqual(early_resend.status_code, 429)
                    first_operation["resend_available_at"] = (
                        bot2.time.monotonic() - 1
                    )
                    resent = web.post(
                        f"/api/auth/{first_id}/resend", headers=headers
                    )
                    self.assertEqual(resent.status_code, 202)
                    self.assertEqual(resent.json()["attempt_id"], first_id)
                    self.assertEqual(
                        clients[first_session_id].requested_phones,
                        ["+84901234567", "+84901234567"],
                    )

                    for account_id in (first_id, second_id):
                        verified = web.post(
                            f"/api/auth/{account_id}/verify",
                            json={"code": "12345"},
                            headers=headers,
                        )
                        self.assertEqual(verified.status_code, 200)

                    second_session_id = account_session_id(second_id)
                    connected_account = next(
                        account
                        for account in web.get("/api/accounts").json()
                        if account["id"] == first_id
                    )
                    self.assertEqual(connected_account["username"], "telegram_user")
                    self.assertEqual(
                        connected_account["display_name"], "Telegram User"
                    )
                    self.assertTrue(
                        (sessions_directory / f"{first_session_id}.session").exists()
                    )

                    class FailedEvent:
                        pattern_match = SimpleNamespace(group=lambda _index: "123")

                        async def respond(self, _text):
                            raise OSError("simulated send failure")

                    manager = web.app.state.manager
                    manager.submit(
                        clients[first_session_id].reply_handler(FailedEvent())
                    ).result(timeout=5)
                    accounts = web.get("/api/accounts").json()
                    self.assertEqual(accounts[0]["country"], "🇻🇳 Việt Nam")
                    self.assertEqual(
                        accounts[0]["status"],
                        "Gửi tin nhắn thất bại. Vui lòng kiểm tra kết nối Telegram.",
                    )
                    self.assertEqual(accounts[0]["sent_today"], 0)
                    self.assertTrue(clients[second_session_id].connected)

                    class SuccessfulEvent:
                        def __init__(self, code):
                            self.pattern_match = SimpleNamespace(
                                group=lambda _index: code
                            )
                            self.sender = SimpleNamespace(
                                username="code_user",
                                first_name="Code",
                            )

                        async def respond(self, _text):
                            return None

                    for code in ("10000", "20000", "30000", "40000", "50000", "60000"):
                        manager = web.app.state.manager
                        manager.submit(
                            clients[first_session_id].reply_handler(
                                SuccessfulEvent(code)
                            )
                        ).result(timeout=5)

                    first_account = next(
                        account
                        for account in web.get("/api/accounts").json()
                        if account["id"] == first_id
                    )
                    self.assertEqual(first_account["sent_today"], 6)
                    self.assertEqual(
                        [item["code"] for item in first_account["recent_codes"]],
                        ["60000", "50000", "40000", "30000", "20000"],
                    )
                    self.assertEqual(
                        first_account["recent_codes"][0]["user"], "@code_user"
                    )
                    saved_stats = bot2.MessageStats(
                        Path(directory) / "message_stats.json"
                    )
                    self.assertEqual(
                        saved_stats.snapshot(first_id)["sent_today"], 6
                    )

                    reconnect = web.post(
                        f"/api/accounts/{second_id}/code",
                        json={},
                        headers=headers,
                    )
                    self.assertEqual(reconnect.status_code, 202)
                    self.assertEqual(reconnect.json()["attempt_id"], second_id)
                    self.assertEqual(
                        web.post(
                            f"/api/auth/{second_id}/verify",
                            json={"code": "12345"},
                            headers=headers,
                        ).status_code,
                        200,
                    )

                    edit = web.post(
                        f"/api/accounts/{first_id}/code",
                        json={"phone": "+84909999999"},
                        headers=headers,
                    )
                    self.assertEqual(edit.status_code, 202)
                    edited_id = edit.json()["attempt_id"]
                    self.assertNotEqual(edited_id, first_id)
                    self.assertEqual(
                        web.post(
                            f"/api/auth/{edited_id}/verify",
                            json={"code": "12345"},
                            headers=headers,
                        ).status_code,
                        200,
                    )
                    edited_session_id = account_session_id(edited_id)
                    self.assertFalse(clients[first_session_id].connected)
                    self.assertTrue(clients[edited_session_id].connected)
                    self.assertEqual(
                        bot2.MessageStats(
                            Path(directory) / "message_stats.json"
                        ).snapshot(first_id)["sent_today"],
                        0,
                    )
                    self.assertFalse(
                        (sessions_directory / f"{first_session_id}.session").exists()
                    )
                    self.assertTrue(
                        (sessions_directory / f"{edited_session_id}.session").exists()
                    )

                    pending = web.post(
                        "/api/accounts",
                        json={"phone": "+84900000000"},
                        headers=headers,
                    )
                    pending_id = pending.json()["attempt_id"]
                    pending_session_id = next(
                        session_id
                        for session_id in clients
                        if session_id.startswith("84900000000_")
                    )
                    pending_session = (
                        sessions_directory / f"{pending_session_id}.session"
                    )
                    self.assertTrue(pending_session.exists())
                    self.assertEqual(
                        web.delete(
                            f"/api/auth/{pending_id}", headers=headers
                        ).status_code,
                        200,
                    )
                    self.assertFalse(pending_session.exists())

                    deleted = web.delete(
                        f"/api/accounts/{edited_id}",
                        headers=headers,
                    )
                    self.assertEqual(deleted.status_code, 200)
                    self.assertFalse(clients[edited_session_id].connected)
                    self.assertFalse(
                        (sessions_directory / f"{edited_session_id}.session").exists()
                    )
                    self.assertTrue(clients[second_session_id].connected)
                    self.assertEqual(
                        web.post("/api/logout", headers=headers).status_code, 200
                    )
                    self.assertEqual(web.get("/api/accounts").status_code, 401)


if __name__ == "__main__":
    unittest.main()
