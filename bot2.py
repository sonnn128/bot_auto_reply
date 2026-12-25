import asyncio
import base64
from datetime import datetime
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR))).expanduser().resolve()
ACCOUNTS_FILE = DATA_DIR / "accounts.json"
SESSIONS_DIR = DATA_DIR / "sessions"
STATS_FILE = DATA_DIR / "message_stats.json"
INDEX_FILE = BASE_DIR / "static" / "index.html"
LEGACY_ACCOUNTS = [("acc1", "+639369821643")]
REPLY_PATTERN = re.compile(r"请回复\s*(\d+)")
PHONE_PATTERN = re.compile(r"^\+\d{6,15}$")
SESSION_FILE_SUFFIXES = (".session", ".session-journal", ".session-wal", ".session-shm")
SESSION_COOKIE = "telegram_manager_session"
SESSION_LIFETIME = 12 * 60 * 60
LOGIN_WINDOW = 5 * 60
LOGIN_ATTEMPT_LIMIT = 5
RESEND_CODE_COOLDOWN_SECONDS = 5
logger = logging.getLogger("telegram_manager")


class Settings:
    def __init__(
        self, api_id, api_hash, web_password, session_secret, host, port, cookie_secure
    ):
        self.api_id = api_id
        self.api_hash = api_hash
        self.web_password = web_password
        self.session_secret = session_secret
        self.host = host
        self.port = port
        self.cookie_secure = cookie_secure

    @classmethod
    def from_environment(cls):
        try:
            api_id = int(os.environ["TELEGRAM_API_ID"])
        except (KeyError, ValueError) as error:
            raise RuntimeError("TELEGRAM_API_ID must be set to your Telegram API ID.") from error
        if api_id <= 0:
            raise RuntimeError("TELEGRAM_API_ID must be a positive integer.")

        api_hash = os.environ.get("TELEGRAM_API_HASH", "")
        if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
            raise RuntimeError("TELEGRAM_API_HASH must be a 32-character Telegram API hash.")

        web_password = os.environ.get("WEB_PASSWORD", "")
        if len(web_password) < 16:
            raise RuntimeError("WEB_PASSWORD must be at least 16 characters long.")

        session_secret = os.environ.get("SESSION_SECRET", "")
        if len(session_secret) < 32:
            raise RuntimeError("SESSION_SECRET must be at least 32 characters long.")

        try:
            port = int(os.environ.get("PORT", "8000"))
        except ValueError as error:
            raise RuntimeError("PORT must be a valid port number.") from error
        if not 1 <= port <= 65535:
            raise RuntimeError("PORT must be between 1 and 65535.")

        cookie_secure_value = os.environ.get("COOKIE_SECURE", "true").lower()
        if cookie_secure_value not in {"true", "false"}:
            raise RuntimeError("COOKIE_SECURE must be true or false.")

        return cls(
            api_id=api_id,
            api_hash=api_hash,
            web_password=web_password,
            session_secret=session_secret,
            host=os.environ.get("HOST", "127.0.0.1"),
            port=port,
            cookie_secure=cookie_secure_value == "true",
        )


def save_accounts(path, accounts):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    temporary_path.write_text(
        json.dumps(accounts, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary_path.replace(path)


def generate_session_id(phone):
    phone_digits = re.sub(r"\D", "", phone)
    return f"{phone_digits}_{secrets.token_hex(8)}"


def delete_session_files(session_id):
    if session_id == "acc1":
        session_path = DATA_DIR / session_id
    elif re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        session_path = SESSIONS_DIR / session_id
    else:
        raise ValueError("Invalid Telegram session ID.")
    for suffix in SESSION_FILE_SUFFIXES:
        path = session_path.with_name(session_path.name + suffix)
        if path.is_file():
            path.unlink()


def load_accounts(path):
    if path.exists():
        accounts = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(accounts, list):
            raise ValueError("The accounts file must contain a list.")
        seen_ids = set()
        seen_phones = set()
        for account in accounts:
            if (
                not isinstance(account, dict)
                or not isinstance(account.get("id"), str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", account["id"])
                or not isinstance(account.get("session"), str)
                or not re.fullmatch(r"[A-Za-z0-9_-]+", account["session"])
                or not isinstance(account.get("phone"), str)
                or not PHONE_PATTERN.fullmatch(account["phone"])
            ):
                raise ValueError("The accounts file contains invalid data.")
            if account["id"] in seen_ids or account["phone"] in seen_phones:
                raise ValueError("The accounts file contains duplicate IDs or phone numbers.")
            seen_ids.add(account["id"])
            seen_phones.add(account["phone"])
        return accounts

    accounts = [
        {"id": f"legacy-{index}", "session": name, "phone": phone}
        for index, (name, phone) in enumerate(LEGACY_ACCOUNTS, start=1)
    ]
    save_accounts(path, accounts)
    return accounts


def migrate_legacy_sessions(accounts, accounts_path):
    legacy_accounts = [account for account in accounts if account["session"] == "acc1"]
    if not legacy_accounts:
        return accounts
    if len(legacy_accounts) > 1:
        raise ValueError("Multiple accounts reference the legacy Telegram session.")

    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    migrated_accounts = [dict(account) for account in accounts]
    migrated_account = next(
        account for account in migrated_accounts if account["session"] == "acc1"
    )
    new_session_id = generate_session_id(migrated_account["phone"])
    source_base = DATA_DIR / "acc1"
    target_base = SESSIONS_DIR / new_session_id
    moves = [
        (
            source_base.with_name(source_base.name + suffix),
            target_base.with_name(target_base.name + suffix),
        )
        for suffix in SESSION_FILE_SUFFIXES
        if source_base.with_name(source_base.name + suffix).is_file()
    ]
    if any(target.is_file() for _, target in moves):
        raise FileExistsError("The target Telegram session file already exists.")

    moved = []
    try:
        for source, target in moves:
            source.replace(target)
            moved.append((source, target))
        migrated_account["session"] = new_session_id
        save_accounts(accounts_path, migrated_accounts)
    except Exception:
        for source, target in reversed(moved):
            try:
                if target.exists() and not source.exists():
                    target.replace(source)
            except OSError:
                logger.exception("Could not roll back Telegram session migration")
        raise
    return migrated_accounts


def normalize_phone(value):
    phone = re.sub(r"[\s()-]", "", value)
    if not PHONE_PATTERN.fullmatch(phone):
        raise ValueError("Vui lòng nhập số điện thoại quốc tế, ví dụ +84901234567.")
    if phone.startswith("+84") and not re.fullmatch(r"\+84\d{9}", phone):
        raise ValueError("Số Việt Nam cần có 9 chữ số sau mã +84.")
    if phone.startswith("+63") and not re.fullmatch(r"\+63\d{10}", phone):
        raise ValueError("Số Philippines cần có 10 chữ số sau mã +63.")
    return phone


def authentication_error_message(error):
    messages = {
        "PhoneNumberInvalidError": "Số điện thoại không hợp lệ.",
        "PhoneNumberBannedError": "Số điện thoại này đã bị Telegram hạn chế.",
        "PhoneCodeInvalidError": "Mã xác minh không đúng. Vui lòng kiểm tra lại.",
        "PhoneCodeExpiredError": "Mã xác minh đã hết hạn. Vui lòng yêu cầu mã mới.",
        "PhoneCodeEmptyError": "Vui lòng nhập mã xác minh.",
        "PasswordHashInvalidError": "Mật khẩu xác minh hai bước không đúng.",
        "PhoneNumberFloodError": "Bạn đã yêu cầu mã quá nhiều lần. Vui lòng thử lại sau.",
        "FloodWaitError": "Bạn thao tác quá nhanh. Vui lòng đợi rồi thử lại.",
        "SendCodeUnavailableError": "Telegram tạm thời không thể gửi mã xác minh cho số này. Vui lòng thử lại sau.",
        "ApiIdInvalidError": "Cấu hình TELEGRAM_API_ID hoặc TELEGRAM_API_HASH không hợp lệ.",
        "ApiIdPublishedFloodError": "TELEGRAM_API_ID đang bị Telegram giới hạn. Vui lòng dùng API ID riêng.",
        "ConnectionError": "Không thể kết nối tới máy chủ Telegram. Vui lòng kiểm tra mạng và thử lại.",
        "TimeoutError": "Kết nối tới máy chủ Telegram bị quá thời gian. Vui lòng thử lại.",
        "OSError": "Lỗi mạng khi kết nối tới máy chủ Telegram. Vui lòng thử lại.",
    }
    if isinstance(error, (ConnectionError, TimeoutError, OSError)):
        return messages.get(
            type(error).__name__,
            "Không thể kết nối tới máy chủ Telegram. Vui lòng kiểm tra mạng và thử lại.",
        )
    return messages.get(
        type(error).__name__,
        "Không thể xác thực với Telegram. Vui lòng kiểm tra thông tin và thử lại.",
    )


def country_for_phone(phone):
    if phone.startswith("+84"):
        return "🇻🇳 Việt Nam"
    if phone.startswith("+63"):
        return "🇵🇭 Philippines"
    return "Khác"


async def sender_label(event):
    sender = getattr(event, "sender", None)
    if sender is None:
        get_sender = getattr(event, "get_sender", None)
        if not callable(get_sender):
            return None
        try:
            sender = await get_sender()
        except Exception:
            logger.debug(
                "Could not retrieve sender details for a Telegram message",
                exc_info=True,
            )
            return None
        if sender is None:
            return None
    username = getattr(sender, "username", None)
    if isinstance(username, str) and username.strip():
        return f"@{username.strip()}"
    name = " ".join(
        value.strip()
        for value in (
            getattr(sender, "first_name", None),
            getattr(sender, "last_name", None),
        )
        if isinstance(value, str) and value.strip()
    )
    return name or None


def telegram_user_identity(user):
    username = getattr(user, "username", None)
    if not isinstance(username, str) or not username.strip():
        username = None
    display_name = " ".join(
        value.strip()
        for value in (
            getattr(user, "first_name", None),
            getattr(user, "last_name", None),
        )
        if isinstance(value, str) and value.strip()
    )
    return {"username": username, "display_name": display_name}


class MessageStats:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.records = self._load()

    def _load(self):
        if not self.path.exists():
            return {}
        records = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(records, dict):
            raise ValueError("The message statistics file must contain an object.")
        for account_id, entry in records.items():
            if (
                not isinstance(account_id, str)
                or not isinstance(entry, dict)
                or not isinstance(entry.get("date"), str)
                or not isinstance(entry.get("count"), int)
                or entry["count"] < 0
                or not isinstance(entry.get("recent"), list)
                or len(entry["recent"]) > 5
                or any(
                    not isinstance(item, dict)
                    or not isinstance(item.get("code"), str)
                    or not isinstance(item.get("sent_at"), str)
                    or ("user" in item and not isinstance(item["user"], str))
                    for item in entry["recent"]
                )
            ):
                raise ValueError("The message statistics file contains invalid data.")
        return records

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary_path.write_text(
            json.dumps(self.records, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary_path.replace(self.path)

    def record_sent(self, account_id, code, user=None):
        now = datetime.now().astimezone()
        today = now.date().isoformat()
        with self.lock:
            entry = self.records.get(
                account_id, {"date": today, "count": 0, "recent": []}
            )
            if entry["date"] != today:
                entry["date"] = today
                entry["count"] = 0
            entry["count"] += 1
            record = {"code": code, "sent_at": now.isoformat(timespec="seconds")}
            if user:
                record["user"] = user
            entry["recent"].insert(0, record)
            entry["recent"] = entry["recent"][:5]
            self.records[account_id] = entry
            self._save()

    def snapshot(self, account_id):
        today = datetime.now().astimezone().date().isoformat()
        with self.lock:
            entry = self.records.get(account_id)
            if not entry:
                return {"sent_today": 0, "recent_codes": []}
            return {
                "sent_today": entry["count"] if entry["date"] == today else 0,
                "recent_codes": list(entry["recent"]),
            }

    def remove(self, account_id):
        with self.lock:
            if account_id in self.records:
                del self.records[account_id]
                self._save()


def encode_session(secret, csrf_token):
    payload = json.dumps(
        {"expires": int(time.time()) + SESSION_LIFETIME, "csrf": csrf_token},
        separators=(",", ":"),
    ).encode("utf-8")
    encoded_payload = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    signature = hmac.new(
        secret.encode("utf-8"), encoded_payload.encode("ascii"), hashlib.sha256
    ).hexdigest()
    return f"{encoded_payload}.{signature}"


def decode_session(secret, token):
    if not token or "." not in token:
        return None
    encoded_payload, signature = token.rsplit(".", 1)
    expected_signature = hmac.new(
        secret.encode("utf-8"), encoded_payload.encode("ascii"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(signature, expected_signature):
        return None
    try:
        payload = base64.urlsafe_b64decode(
            encoded_payload + "=" * (-len(encoded_payload) % 4)
        )
        session = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (
        not isinstance(session, dict)
        or not isinstance(session.get("expires"), int)
        or session["expires"] < int(time.time())
        or not isinstance(session.get("csrf"), str)
    ):
        return None
    return session


class AccountManager:
    def __init__(self, api_id, api_hash, on_status, on_sent):
        self.api_id = api_id
        self.api_hash = api_hash
        self.on_status = on_status
        self.on_sent = on_sent
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(
            target=self._run_loop, name="telegram-clients", daemon=True
        )
        self.clients = {}
        self.tasks = {}
        self.pending = {}
        self.handlers = {}
        self.identities = {}
        self.thread.start()

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()
        self.loop.close()

    def submit(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop)

    def _new_client(self, session_id):
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        session_path = SESSIONS_DIR / session_id
        return TelegramClient(str(session_path), self.api_id, self.api_hash)

    def _set_status(self, account_id, status):
        self.on_status(account_id, status)

    def _install_reply_handler(self, account_id, client):
        if self.handlers.get(account_id) is client:
            return

        @client.on(
            events.NewMessage(
                incoming=True,
                func=lambda event: event.is_private,
                pattern=REPLY_PATTERN,
            )
        )
        async def reply(event):
            code = event.pattern_match.group(1)
            await asyncio.sleep(random.randint(3, 15))
            try:
                await event.respond(code)
            except Exception as error:
                self._set_status(
                    account_id, "Gửi tin nhắn thất bại. Vui lòng kiểm tra kết nối Telegram."
                )
                logger.exception("Reply failed for account %s", account_id)
                return
            try:
                self.on_sent(account_id, code, await sender_label(event))
            except OSError as error:
                self._set_status(account_id, "Không thể lưu thống kê mã đã gửi.")
                logger.exception("Could not persist sent-code statistics")
                return
            self._set_status(account_id, "Đang chạy")

        self.handlers[account_id] = client

    def _start_runtime(self, account_id, client):
        self.clients[account_id] = client
        self._install_reply_handler(account_id, client)
        task = self.tasks.get(account_id)
        if task is None or task.done():
            task = self.loop.create_task(client.run_until_disconnected())
            self.tasks[account_id] = task

            def report_disconnect(completed_task):
                if self.clients.get(account_id) is not client:
                    return
                self.tasks.pop(account_id, None)
                if completed_task.cancelled():
                    return
                error = completed_task.exception()
                if error:
                    self._set_status(
                        account_id, "Lỗi kết nối Telegram. Vui lòng chọn Kết nối lại."
                    )
                    logger.error(
                        "Telegram connection stopped for account %s",
                        account_id,
                        exc_info=(type(error), error, error.__traceback__),
                    )
                else:
                    self._set_status(account_id, "Đã ngắt kết nối")

            task.add_done_callback(report_disconnect)

    async def start_saved(self, account_id, phone, session_id):
        client = self._new_client(session_id)
        ready = False
        try:
            await client.connect()
            if not await client.is_user_authorized():
                self._set_status(account_id, "Cần kết nối lại")
                return
            self.identities[account_id] = telegram_user_identity(
                await client.get_me()
            )
            self._start_runtime(account_id, client)
            ready = True
            self._set_status(account_id, "Đang chạy")
        except Exception as error:
            self._set_status(
                account_id, "Lỗi kết nối Telegram. Vui lòng chọn Kết nối lại."
            )
            raise
        finally:
            if not ready:
                await client.disconnect()

    async def request_code(
        self, account_id, phone, session_id, temporary_session=False
    ):
        client = self.clients.get(account_id)
        previous = self.pending.get(account_id)
        if client is None and previous:
            client = previous["client"]
        created = client is None
        if created:
            client = self._new_client(session_id)

        sent = False
        try:
            if not client.is_connected():
                await client.connect()
            result = await client.send_code_request(phone)
            previous = self.pending.get(account_id)
            if previous and previous["client"] is not client:
                await previous["client"].disconnect()
            self.pending[account_id] = {
                "client": client,
                "phone": phone,
                "phone_code_hash": result.phone_code_hash,
                "session": session_id,
                "temporary_session": temporary_session,
            }
            sent = True
            self._set_status(account_id, "Đã gửi mã xác minh")
        finally:
            if created and not sent:
                await client.disconnect()
                if temporary_session:
                    delete_session_files(session_id)

    async def verify_code(self, account_id, code):
        attempt = self.pending[account_id]
        try:
            await attempt["client"].sign_in(
                phone=attempt["phone"],
                code=code,
                phone_code_hash=attempt["phone_code_hash"],
            )
        except SessionPasswordNeededError:
            return False
        await self._finish_authentication(account_id, attempt["client"])
        return True

    async def verify_password(self, account_id, password):
        attempt = self.pending[account_id]
        await attempt["client"].sign_in(password=password)
        await self._finish_authentication(account_id, attempt["client"])

    async def _finish_authentication(self, account_id, client):
        self.identities[account_id] = telegram_user_identity(await client.get_me())
        self._start_runtime(account_id, client)
        self.pending.pop(account_id, None)
        self._set_status(account_id, "Đang chạy")

    async def cancel_pending(self, account_id):
        attempt = self.pending.pop(account_id, None)
        if attempt and self.clients.get(account_id) is not attempt["client"]:
            await attempt["client"].disconnect()
            if attempt.get("temporary_session"):
                delete_session_files(attempt["session"])

    async def remove_account(self, account_id, session_id, delete_session=False):
        attempt = self.pending.pop(account_id, None)
        client = self.clients.pop(account_id, None)
        if attempt and attempt["client"] is not client:
            await attempt["client"].disconnect()
        if client:
            task = self.tasks.pop(account_id, None)
            await client.disconnect()
            if task:
                await asyncio.gather(task, return_exceptions=True)
        self.handlers.pop(account_id, None)
        self.identities.pop(account_id, None)
        if delete_session:
            delete_session_files(session_id)

    async def close(self):
        temporary_sessions = {
            attempt["session"]
            for attempt in self.pending.values()
            if attempt.get("temporary_session")
        }
        clients = {
            id(client): client
            for client in list(self.clients.values())
            + [item["client"] for item in self.pending.values()]
        }
        tasks = list(self.tasks.values())
        self.clients.clear()
        self.pending.clear()
        self.tasks.clear()
        self.handlers.clear()
        self.identities.clear()
        await asyncio.gather(
            *(client.disconnect() for client in clients.values()),
            return_exceptions=True,
        )
        await asyncio.gather(*tasks, return_exceptions=True)
        for session_id in temporary_sessions:
            delete_session_files(session_id)


class LoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class AccountCreate(BaseModel):
    phone: str = Field(min_length=1, max_length=32)


class AccountCodeRequest(BaseModel):
    phone: str | None = Field(default=None, max_length=32)


class CodeVerification(BaseModel):
    code: str = Field(min_length=1, max_length=64)


class PasswordVerification(BaseModel):
    password: str = Field(min_length=1, max_length=256)


def get_account(request, account_id):
    return next(
        (
            account
            for account in request.app.state.accounts
            if account["id"] == account_id
        ),
        None,
    )


async def run_manager(request, coroutine):
    manager = request.app.state.manager
    return await asyncio.wrap_future(manager.submit(coroutine))


async def begin_authentication(request, account_id, phone, session_id, replace_id):
    temporary_session = not any(
        account["session"] == session_id for account in request.app.state.accounts
    )
    request.app.state.pending_operations[account_id] = {
        "id": account_id,
        "session": session_id,
        "phone": phone,
        "replace_id": replace_id,
        "temporary_session": temporary_session,
    }
    try:
        await run_manager(
            request,
            request.app.state.manager.request_code(
                account_id,
                phone,
                session_id,
                temporary_session=temporary_session,
            ),
        )
        request.app.state.pending_operations[account_id][
            "resend_available_at"
        ] = time.monotonic() + RESEND_CODE_COOLDOWN_SECONDS
    except Exception as error:
        logger.exception("Failed to request Telegram code for %s", phone)
        request.app.state.pending_operations.pop(account_id, None)
        raise HTTPException(
            status_code=400, detail=authentication_error_message(error)
        ) from error
    return {"attempt_id": account_id, "phone": phone}


async def finish_authentication(request, attempt_id):
    operation = request.app.state.pending_operations.get(attempt_id)
    if not operation:
        raise HTTPException(status_code=404, detail="Không tìm thấy yêu cầu xác minh.")

    async with request.app.state.accounts_lock:
        old_account = next(
            (
                item
                for item in request.app.state.accounts
                if item["id"] == operation["replace_id"]
            ),
            None,
        )
        duplicate = next(
            (
                account
                for account in request.app.state.accounts
                if account["phone"] == operation["phone"]
                and account["id"] != operation["replace_id"]
                and account["id"] != attempt_id
            ),
            None,
        )
        if duplicate:
            await run_manager(
                request,
                request.app.state.manager.remove_account(
                    attempt_id,
                    operation["session"],
                    delete_session=operation["temporary_session"],
                ),
            )
            request.app.state.pending_operations.pop(attempt_id, None)
            raise HTTPException(status_code=409, detail="Số điện thoại này đã được thêm.")

        account = {
            "id": attempt_id,
            "session": operation["session"],
            "phone": operation["phone"],
        }
        accounts = [
            item
            for item in request.app.state.accounts
            if item["id"] not in (operation["replace_id"], attempt_id)
        ]
        accounts.append(account)
        try:
            await asyncio.to_thread(save_accounts, ACCOUNTS_FILE, accounts)
        except OSError as error:
            await run_manager(
                request,
                request.app.state.manager.remove_account(
                    attempt_id,
                    operation["session"],
                    delete_session=operation["temporary_session"],
                ),
            )
            request.app.state.pending_operations.pop(attempt_id, None)
            raise HTTPException(
                status_code=500, detail="Không thể lưu danh sách tài khoản."
            ) from error

        request.app.state.accounts = accounts
        request.app.state.pending_operations.pop(attempt_id, None)

    replace_id = operation["replace_id"]
    if replace_id and replace_id != attempt_id:
        if old_account:
            await run_manager(
                request,
                request.app.state.manager.remove_account(
                    replace_id, old_account["session"], delete_session=True
                ),
            )
            await asyncio.to_thread(request.app.state.stats.remove, replace_id)
    return {"account": account}


@asynccontextmanager
async def lifespan(app):
    settings = Settings.from_environment()
    accounts = load_accounts(ACCOUNTS_FILE)
    accounts = migrate_legacy_sessions(accounts, ACCOUNTS_FILE)
    status_lock = threading.Lock()
    statuses = {}
    stats = MessageStats(STATS_FILE)

    def set_status(account_id, status):
        with status_lock:
            statuses[account_id] = status

    manager = AccountManager(
        settings.api_id, settings.api_hash, set_status, stats.record_sent
    )
    app.state.settings = settings
    app.state.accounts = accounts
    app.state.accounts_lock = asyncio.Lock()
    app.state.manager = manager
    app.state.status_lock = status_lock
    app.state.statuses = statuses
    app.state.stats = stats
    app.state.pending_operations = {}
    app.state.login_attempts = {}

    async def start_saved_account(account):
        try:
            await asyncio.wrap_future(
                manager.submit(
                    manager.start_saved(
                        account["id"], account["phone"], account["session"]
                    )
                )
            )
        except Exception as error:
            logger.error(
                "Could not start saved account %s: %s", account["id"], error
            )

    await asyncio.gather(
        *(start_saved_account(account) for account in accounts)
    )

    try:
        yield
    finally:
        await asyncio.wrap_future(manager.submit(manager.close()))
        manager.loop.call_soon_threadsafe(manager.loop.stop)
        await asyncio.to_thread(manager.thread.join, 5)


app = FastAPI(
    title="Telegram Reply Manager",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_request, _error):
    return JSONResponse(
        status_code=422,
        content={"detail": "Thông tin gửi lên không hợp lệ. Vui lòng kiểm tra lại."},
    )


@app.middleware("http")
async def authenticate_requests(request, call_next):
    if request.url.path in {"/", "/healthz", "/api/login"}:
        return await call_next(request)

    settings = getattr(request.app.state, "settings", None)
    if settings is None:
        return JSONResponse(
            status_code=503,
            content={"detail": "Dịch vụ đang khởi động. Vui lòng thử lại."},
        )

    session = decode_session(
        settings.session_secret, request.cookies.get(SESSION_COOKIE)
    )
    if not session:
        return JSONResponse(status_code=401, content={"detail": "Vui lòng đăng nhập."})

    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        csrf_token = request.headers.get("x-csrf-token", "")
        if not hmac.compare_digest(csrf_token, session["csrf"]):
            return JSONResponse(
                status_code=403,
                content={"detail": "Phiên bảo mật không hợp lệ. Vui lòng tải lại trang."},
            )

    request.state.session = session
    return await call_next(request)


@app.get("/")
async def index():
    return FileResponse(INDEX_FILE, media_type="text/html; charset=utf-8")


@app.get("/healthz")
async def health():
    return {"status": "ok"}


@app.post("/api/login")
async def login(payload: LoginRequest, request: Request):
    settings = request.app.state.settings
    remote_ip = request.client.host if request.client else "unknown"
    now = time.time()
    attempts = {
        ip: [timestamp for timestamp in timestamps if now - timestamp < LOGIN_WINDOW]
        for ip, timestamps in request.app.state.login_attempts.items()
    }
    attempts = {ip: values for ip, values in attempts.items() if values}
    request.app.state.login_attempts = attempts
    current_attempts = attempts.get(remote_ip, [])
    if len(current_attempts) >= LOGIN_ATTEMPT_LIMIT:
        raise HTTPException(
            status_code=429,
            detail="Bạn đã đăng nhập sai quá nhiều lần. Vui lòng thử lại sau.",
        )

    if not hmac.compare_digest(payload.password, settings.web_password):
        current_attempts.append(now)
        attempts[remote_ip] = current_attempts
        raise HTTPException(status_code=401, detail="Mật khẩu không chính xác.")

    attempts.pop(remote_ip, None)
    csrf_token = secrets.token_urlsafe(32)
    response = JSONResponse({"csrf_token": csrf_token})
    response.set_cookie(
        key=SESSION_COOKIE,
        value=encode_session(settings.session_secret, csrf_token),
        max_age=SESSION_LIFETIME,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
        path="/",
    )
    return response


@app.get("/api/session")
async def session_info(request: Request):
    return {"csrf_token": request.state.session["csrf"]}


@app.post("/api/logout")
async def logout(request: Request):
    response = JSONResponse({"ok": True})
    response.delete_cookie(
        key=SESSION_COOKIE,
        httponly=True,
        secure=request.app.state.settings.cookie_secure,
        samesite="strict",
        path="/",
    )
    return response


@app.get("/api/accounts")
async def list_accounts(request: Request):
    with request.app.state.status_lock:
        statuses = dict(request.app.state.statuses)
    async with request.app.state.accounts_lock:
        accounts = list(request.app.state.accounts)
    identities = request.app.state.manager.identities
    return [
        {
            "id": account["id"],
            "phone": account["phone"],
            "country": country_for_phone(account["phone"]),
            "status": statuses.get(account["id"], "Đã ngắt kết nối"),
            **identities.get(
                account["id"], {"username": None, "display_name": ""}
            ),
            **request.app.state.stats.snapshot(account["id"]),
        }
        for account in accounts
    ]


@app.post("/api/accounts", status_code=202)
async def create_account(payload: AccountCreate, request: Request):
    try:
        phone = normalize_phone(payload.phone)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    async with request.app.state.accounts_lock:
        if any(
            account["phone"] == phone
            for account in request.app.state.accounts
        ):
            raise HTTPException(
                status_code=409, detail="Số điện thoại này đã được thêm."
        )

        pending_create = next(
            (
                operation
                for operation in request.app.state.pending_operations.values()
                if operation["phone"] == phone
                and operation["replace_id"] is None
            ),
            None,
        )
        if pending_create:
            return {
                "attempt_id": pending_create["id"],
                "phone": phone,
                "resumed": True,
            }

        if any(
            operation["phone"] == phone
            for operation in request.app.state.pending_operations.values()
        ):
            raise HTTPException(
                status_code=409,
                detail="Số điện thoại này đang có yêu cầu sửa tài khoản chờ xác minh.",
            )

    attempt_id = uuid.uuid4().hex
    session_id = generate_session_id(phone)
    return await begin_authentication(
        request, attempt_id, phone, session_id, replace_id=None
    )


@app.post("/api/accounts/{account_id}/code", status_code=202)
async def request_account_code(
    account_id: str, payload: AccountCodeRequest, request: Request
):
    async with request.app.state.accounts_lock:
        account = get_account(request, account_id)
        if not account:
            raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản.")
        try:
            phone = normalize_phone(payload.phone or account["phone"])
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

        if any(
            item["phone"] == phone and item["id"] != account_id
            for item in request.app.state.accounts
        ):
            raise HTTPException(status_code=409, detail="Số điện thoại này đã được thêm.")
        if any(
            operation["phone"] == phone
            and operation["replace_id"] != account_id
            and operation["id"] != account_id
            for operation in request.app.state.pending_operations.values()
        ):
            raise HTTPException(
                status_code=409,
                detail="Số điện thoại này đang có yêu cầu đăng nhập chờ xử lý.",
            )

        if phone == account["phone"]:
            attempt_id = account_id
            session_id = account["session"]
            replace_id = None
        else:
            attempt_id = uuid.uuid4().hex
            session_id = generate_session_id(phone)
            replace_id = account_id

    return await begin_authentication(
        request, attempt_id, phone, session_id, replace_id=replace_id
    )


@app.post("/api/auth/{attempt_id}/verify")
async def verify_code(
    attempt_id: str, payload: CodeVerification, request: Request
):
    if attempt_id not in request.app.state.pending_operations:
        raise HTTPException(status_code=404, detail="Không tìm thấy yêu cầu xác minh.")
    try:
        verified = await run_manager(
            request,
            request.app.state.manager.verify_code(attempt_id, payload.code.strip()),
        )
    except Exception as error:
        logger.exception("Failed to verify Telegram code for attempt %s", attempt_id)
        raise HTTPException(
            status_code=400, detail=authentication_error_message(error)
        ) from error
    if not verified:
        return {"two_factor_required": True}
    return await finish_authentication(request, attempt_id)


@app.post("/api/auth/{attempt_id}/resend", status_code=202)
async def resend_authentication_code(attempt_id: str, request: Request):
    operation = request.app.state.pending_operations.get(attempt_id)
    if not operation:
        raise HTTPException(status_code=404, detail="Không tìm thấy yêu cầu xác minh.")

    remaining = operation.get("resend_available_at", 0) - time.monotonic()
    if remaining > 0:
        wait_seconds = max(1, int(remaining + 0.999))
        raise HTTPException(
            status_code=429,
            detail=f"Vui lòng đợi {wait_seconds} giây rồi gửi lại mã.",
        )

    try:
        await run_manager(
            request,
            request.app.state.manager.request_code(
                attempt_id,
                operation["phone"],
                operation["session"],
                temporary_session=operation["temporary_session"],
            ),
        )
    except Exception as error:
        logger.exception("Failed to resend Telegram code for attempt %s", attempt_id)
        raise HTTPException(
            status_code=400, detail=authentication_error_message(error)
        ) from error

    operation["resend_available_at"] = (
        time.monotonic() + RESEND_CODE_COOLDOWN_SECONDS
    )
    return {
        "attempt_id": attempt_id,
        "phone": operation["phone"],
        "resend_after_seconds": RESEND_CODE_COOLDOWN_SECONDS,
    }


@app.post("/api/auth/{attempt_id}/password")
async def verify_password(
    attempt_id: str, payload: PasswordVerification, request: Request
):
    if attempt_id not in request.app.state.pending_operations:
        raise HTTPException(status_code=404, detail="Không tìm thấy yêu cầu xác minh.")
    try:
        await run_manager(
            request,
            request.app.state.manager.verify_password(
                attempt_id, payload.password
            ),
        )
    except Exception as error:
        logger.exception("Failed to verify Telegram 2FA password for attempt %s", attempt_id)
        raise HTTPException(
            status_code=400, detail=authentication_error_message(error)
        ) from error
    return await finish_authentication(request, attempt_id)


@app.delete("/api/auth/{attempt_id}")
async def cancel_authentication(attempt_id: str, request: Request):
    operation = request.app.state.pending_operations.pop(attempt_id, None)
    if not operation:
        return {"ok": True}
    await run_manager(
        request,
        request.app.state.manager.cancel_pending(attempt_id),
    )
    return {"ok": True}


@app.delete("/api/accounts/{account_id}")
async def delete_account(account_id: str, request: Request):
    async with request.app.state.accounts_lock:
        account = get_account(request, account_id)
        if not account:
            raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản.")
        attempts_to_cancel = [
            attempt_id
            for attempt_id, operation in request.app.state.pending_operations.items()
            if operation["replace_id"] == account_id
        ]
        for attempt_id in attempts_to_cancel:
            request.app.state.pending_operations.pop(attempt_id, None)
            await run_manager(
                request,
                request.app.state.manager.cancel_pending(attempt_id),
            )

        await run_manager(
            request,
            request.app.state.manager.remove_account(
                account_id, account["session"], delete_session=True
            ),
        )
        accounts = [
            item for item in request.app.state.accounts if item["id"] != account_id
        ]
        await asyncio.to_thread(save_accounts, ACCOUNTS_FILE, accounts)
        request.app.state.accounts = accounts
        await asyncio.to_thread(request.app.state.stats.remove, account_id)
        with request.app.state.status_lock:
            request.app.state.statuses.pop(account_id, None)
    return {"ok": True}


if __name__ == "__main__":
    settings = Settings.from_environment()
    uvicorn.run(
        "bot2:app",
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
    )
