from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import shutil
import sqlite3
import tempfile
import unittest
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import date, datetime, time as dt_time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
from telegram import ReplyKeyboardMarkup

from tendura.config import Settings
from tendura.core.notification_state import NotificationState
from tendura.core.profiles import ProfileStore
from tendura.telegram import accounts
from tendura.telegram.accounts import (
    connect_command,
    delete_command,
    invite_command,
    start_command,
)
from tendura.telegram.bot import _today, build_application
from tendura.training_endurance import client as te_client
from tendura.training_endurance import oauth as te_oauth
from tendura.training_endurance.client import GRAPHQL_URL
from tendura.training_endurance.oauth import (
    DISCOVERY_URL,
    PROVIDER,
    SCOPES,
)

AUTHORIZE_URL = "https://oauth.trainingendurance.com/authorize"
TOKEN_URL = "https://oauth.trainingendurance.com/token"
REDIRECT_URI = "https://bot.example/te/callback"
CALLBACK_PATH = "/te/callback"
CLIENT_ID = "acceptance-client"
KEY = b"0123456789abcdef0123456789abcdef"
SCOPE_VALUE = " ".join(SCOPES)
OWNER_ID = 9000
REAL_ASYNC_CLIENT = httpx.AsyncClient


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


class OAuthAcceptanceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "state.sqlite3"
        self.settings = Settings.from_environ(
            {
                "TENDURA_TELEGRAM_TOKEN": "123:token",
                "TENDURA_ADMIN_TELEGRAM_ID": str(OWNER_ID),
                "TENDURA_STATE_DB": str(self.db_path),
                "TENDURA_COROS_OAUTH_FILE": str(
                    Path(self.tmp.name) / "coros-oauth.json"
                ),
                "TENDURA_TE_OAUTH_CLIENT_ID": CLIENT_ID,
                "TENDURA_TE_OAUTH_REDIRECT_URI": REDIRECT_URI,
                "TENDURA_TE_OAUTH_CALLBACK_PORT": "8088",
                "TENDURA_TE_OAUTH_KEY": base64.b64encode(KEY).decode("ascii"),
                "TENDURA_TE_OAUTH_KEY_VERSION": "1",
            }
        )
        self.now = 2_000_000_000.0
        self.code_challenges: dict[str, str] = {}
        self.code_athletes: dict[str, str] = {}
        self.access_tokens: dict[str, str] = {}
        self.refresh_tokens: dict[str, str] = {}
        self.revoked_refresh_tokens: set[str] = set()
        self.token_serial = 0
        self.code_serial = 0
        self.pkce_checks: list[tuple[str, str, str]] = []
        self.refresh_requests: list[dict[str, str]] = []
        self.graphql_requests: list[dict] = []
        self.workouts: dict[str, list[dict]] = {"athlete-a": [], "athlete-b": []}
        self.secrets: set[str] = {
            base64.b64encode(KEY).decode("ascii"),
        }
        self.servers = []
        self.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle_http),
            trust_env=False,
        )
        self.addAsyncCleanup(self.http.aclose)

        def factory(*args, **kwargs):
            return REAL_ASYNC_CLIENT(
                transport=httpx.MockTransport(self._handle_http),
                trust_env=False,
            )

        fake_httpx = SimpleNamespace(
            AsyncClient=factory,
            HTTPError=httpx.HTTPError,
        )
        for module in (te_client, te_oauth):
            patcher = patch.object(module, "httpx", fake_httpx)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.assertIs(httpx.AsyncClient, REAL_ASYNC_CLIENT)

    async def asyncTearDown(self) -> None:
        for server in list(self.servers):
            await server.close()
        self.servers.clear()

    def _issue_tokens(self, athlete: str, request: httpx.Request):
        self.token_serial += 1
        access_token = f"access-secret-{athlete}-{self.token_serial}"
        refresh_token = f"refresh-secret-{athlete}-{self.token_serial}"
        self.secrets.update((access_token, refresh_token))
        self.access_tokens[access_token] = athlete
        self.refresh_tokens[refresh_token] = athlete
        return httpx.Response(
            200,
            json={
                "access_token": access_token,
                "refresh_token": refresh_token,
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": SCOPE_VALUE,
            },
            request=request,
        )

    def _handle_http(self, request: httpx.Request):
        url = str(request.url)
        if request.method == "GET" and url == DISCOVERY_URL:
            return httpx.Response(
                200,
                json={
                    "authorization_endpoint": AUTHORIZE_URL,
                    "token_endpoint": TOKEN_URL,
                },
                request=request,
            )
        if request.method == "POST" and url == TOKEN_URL:
            form = {
                key: values[-1]
                for key, values in parse_qs(
                    request.content.decode(), keep_blank_values=True
                ).items()
            }
            if form.get("grant_type") == "authorization_code":
                code = form.get("code", "")
                verifier = form.get("code_verifier", "")
                expected = self.code_challenges.pop(code, None)
                athlete = self.code_athletes.pop(code, None)
                if (
                    expected is None
                    or athlete is None
                    or form.get("client_id") != CLIENT_ID
                    or form.get("redirect_uri") != REDIRECT_URI
                    or not verifier
                ):
                    return httpx.Response(
                        400,
                        json={"error": "invalid_request"},
                        request=request,
                    )
                try:
                    actual = (
                        base64.urlsafe_b64encode(
                            hashlib.sha256(verifier.encode("ascii")).digest()
                        )
                        .rstrip(b"=")
                        .decode("ascii")
                    )
                except (UnicodeEncodeError, ValueError):
                    actual = ""
                self.secrets.add(verifier)
                self.pkce_checks.append((athlete, expected, actual))
                if actual != expected:
                    return httpx.Response(
                        400,
                        json={"error": "invalid_request"},
                        request=request,
                    )
                return self._issue_tokens(athlete, request)
            if form.get("grant_type") == "refresh_token":
                self.refresh_requests.append(form)
                refresh = form.get("refresh_token", "")
                athlete = self.refresh_tokens.get(refresh)
                if athlete is None or refresh in self.revoked_refresh_tokens:
                    return httpx.Response(
                        400,
                        json={"error": "invalid_grant"},
                        request=request,
                    )
                self.refresh_tokens.pop(refresh, None)
                return self._issue_tokens(athlete, request)
            self.fail(f"unexpected token grant {form.get('grant_type')}")
        if request.method == "POST" and url == GRAPHQL_URL:
            token = request.headers.get("authorization", "").removeprefix(
                "Bearer "
            )
            athlete = self.access_tokens.get(token)
            payload = json.loads(request.content)
            query = payload.get("query", "")
            self.graphql_requests.append(
                {
                    "token": token,
                    "athlete": athlete,
                    "headers": dict(request.headers),
                    "payload": payload,
                }
            )
            if athlete is None:
                return httpx.Response(
                    401,
                    json={"errors": [{"message": "unauthorized"}]},
                    request=request,
                )
            if "userInfo" in query:
                return httpx.Response(
                    200,
                    json={"data": {"userInfo": {"id": athlete}}},
                    request=request,
                )
            if "calendarItems" in query:
                requested = payload["variables"]["request"]
                dates = set(requested["dates"])
                records = []
                if requested["userID"] == athlete:
                    for workout in self.workouts[athlete]:
                        if workout["date"] not in dates:
                            continue
                        records.append(
                            {
                                "id": workout["id"],
                                "date": workout["date"],
                                "sort": 1,
                                "type": "WORKOUT",
                                "userID": athlete,
                                "data": {
                                    "__typename": "Workout",
                                    "name": workout["title"],
                                },
                            }
                        )
                return httpx.Response(
                    200,
                    json={"data": {"calendarItems": {"records": records}}},
                    request=request,
                )
        self.fail(f"unexpected request {request.method} {url}")

    async def _build_app(self):
        app = build_application(self.settings)
        app.user_data = defaultdict(dict)
        oauth = app.bot_data["te_oauth"]
        oauth._http = self.http
        oauth._clock = lambda: self.now
        server = app.bot_data["te_callback"]
        server.port = 0
        server.return_url = "tg://resolve?domain=tendura_bot"
        await server.start()
        self.servers.append(server)
        return app, server

    @contextmanager
    def _capture_logs(self):
        handler = _LogCapture()
        root = logging.getLogger()
        previous_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            yield handler.messages
        finally:
            root.removeHandler(handler)
            root.setLevel(previous_level)

    def _store(self, app) -> ProfileStore:
        return app.bot_data["profile_store"]

    def _oauth(self, app):
        return app.bot_data["te_oauth"]

    def _context(self, app, user_id: int, args: tuple[str, ...] = ()):
        return SimpleNamespace(
            application=app,
            user_data=app.user_data[user_id],
            args=list(args),
            bot=SimpleNamespace(
                username="tendura_bot",
                get_me=AsyncMock(
                    return_value=SimpleNamespace(username="tendura_bot")
                ),
            ),
        )

    def _message_update(self, user_id: int):
        message = SimpleNamespace(
            text=None, photo=None, reply_text=AsyncMock(), reply_photo=AsyncMock()
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_chat=SimpleNamespace(id=user_id, type="private"),
            effective_message=message,
            callback_query=None,
        )
        return update, message

    def _callback_update(self, user_id: int, data: str):
        message = SimpleNamespace(text=None, reply_text=AsyncMock())
        query = SimpleNamespace(
            data=data,
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            message=message,
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_chat=SimpleNamespace(id=user_id, type="private"),
            effective_message=message,
            callback_query=query,
        )
        return update, query

    async def _command(
        self,
        handler,
        user_id: int,
        app,
        *,
        args: tuple[str, ...] = (),
    ):
        update, message = self._message_update(user_id)
        await handler(update, self._context(app, user_id, args))
        call = message.reply_text.await_args
        self.assertIsNotNone(call)
        return call.args[0], call.kwargs.get("reply_markup")

    async def _callback(self, user_id: int, app, data: str):
        update, query = self._callback_update(user_id, data)
        await accounts._account_callback(update, self._context(app, user_id))
        call = query.edit_message_text.await_args
        if call is None:
            call = query.message.reply_text.await_args
        self.assertIsNotNone(call)
        return call.args[0], call.kwargs.get("reply_markup")

    @staticmethod
    def _buttons(markup):
        return {
            button.text: button
            for row in markup.inline_keyboard
            for button in row
        }

    async def _http_get(self, port: int, target: str) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(
                (
                    f"GET {target} HTTP/1.1\r\n"
                    "Host: bot.example\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
            )
            await writer.drain()
            return await asyncio.wait_for(reader.read(), 5)
        finally:
            writer.close()
            await writer.wait_closed()

    async def _invite(self, app) -> str:
        text, _ = await self._command(invite_command, OWNER_ID, app)
        match = re.search(
            r"https://t\.me/tendura_bot\?start=([A-Za-z0-9_-]+)", text
        )
        self.assertIsNotNone(match)
        token = match.group(1)
        self.secrets.add(token)
        return token

    async def _login(self, app, server, user_id: int, athlete: str):
        update, message = self._message_update(user_id)
        await connect_command(update, self._context(app, user_id))
        photo_call = message.reply_photo.await_args
        self.assertIsNotNone(photo_call)
        text = photo_call.kwargs["caption"]
        markup = photo_call.kwargs["reply_markup"]
        self.assertTrue(photo_call.kwargs["photo"].startswith(b"\x89PNG"))
        self.assertIn("как на фото", text)
        self.assertIn("Проверить подключение", text)
        button = self._buttons(markup)["Открыть Training Endurance"]
        link = button.url
        self.assertTrue(link.startswith(AUTHORIZE_URL + "?"))
        query = {
            key: values[-1]
            for key, values in parse_qs(urlsplit(link).query).items()
        }
        self.assertEqual(CLIENT_ID, query["client_id"])
        self.assertEqual(REDIRECT_URI, query["redirect_uri"])
        self.assertEqual(SCOPE_VALUE, query["scope"])
        self.assertEqual("S256", query["code_challenge_method"])
        state = query["state"]
        self.secrets.add(state)
        self.code_serial += 1
        code = f"code-secret-{athlete}-{self.code_serial}"
        self.secrets.add(code)
        self.code_challenges[code] = query["code_challenge"]
        self.code_athletes[code] = athlete
        port = server.server.sockets[0].getsockname()[1]
        self.assertEqual(
            "127.0.0.1", server.server.sockets[0].getsockname()[0]
        )
        callback = await self._http_get(
            port, f"{CALLBACK_PATH}?state={state}&code={code}"
        )
        self.assertIn(b"303 See Other", callback)
        self.assertIn(b"Location: tg://resolve?domain=tendura_bot\r\n", callback)
        self.assertNotIn(state.encode(), callback)
        self.assertNotIn(code.encode(), callback)
        result = await self._http_get(port, f"{CALLBACK_PATH}/result")
        self.assertIn(b"303 See Other", result)
        self.assertIn(b"Location: tg://resolve?domain=tendura_bot\r\n", result)
        self.assertNotIn("подтвердите привязку".encode(), result)
        self.assertNotIn(state.encode(), result)
        self.assertNotIn(code.encode(), result)

        profile = self._store(app).get_profile_by_telegram_id(user_id)
        self.assertIsNotNone(profile)
        self.assertIsNone(
            self._store(app).load_connection(profile.id, PROVIDER)
        )
        check_text, check_markup = await self._callback(
            user_id, app, "ac:check"
        )
        self.assertIn("✅ Training Endurance успешно подключён!", check_text)
        self.assertIn("/profile", check_text)
        self.assertEqual(
            ["Подключить TE повторно", "Проверить подключение с TE"],
            [button.text for button in check_markup.keyboard[-1]],
        )
        connection = self._store(app).load_connection(profile.id, PROVIDER)
        self.assertIsNotNone(connection)
        self.assertEqual(athlete, connection.external_id)
        return connection

    async def test_two_participants_journey_isolation_and_no_secrets_in_logs(
        self,
    ) -> None:
        with self._capture_logs() as log_messages:
            app, server = await self._build_app()
            owner = self._store(app).get_profile_by_telegram_id(OWNER_ID)
            self.assertIsNotNone(owner)

            token_a = await self._invite(app)
            token_b = await self._invite(app)
            self.assertNotEqual(token_a, token_b)
            participants = ((2001, token_a, "athlete-a"), (2002, token_b, "athlete-b"))
            profiles = {}
            for user_id, token, athlete in participants:
                text, markup = await self._command(
                    start_command, user_id, app, args=(token,)
                )
                self.assertEqual(accounts.PRE_CONNECT_GREETING, text)
                self.assertIsInstance(markup, ReplyKeyboardMarkup)
                self.assertEqual(
                    [[accounts.CONNECT_LABEL]],
                    [[button.text for button in row] for row in markup.keyboard],
                )
                profile = self._store(app).get_profile_by_telegram_id(user_id)
                self.assertIsNotNone(profile)
                self.assertEqual("active", profile.status)
                self.assertEqual(dt_time(7, 0), profile.notification_time)
                profiles[user_id] = profile

            connections = {}
            for user_id, _, athlete in participants:
                connections[user_id] = await self._login(
                    app, server, user_id, athlete
                )
            self.assertEqual(
                {"athlete-a", "athlete-b"},
                {conn.external_id for conn in connections.values()},
            )

            today = datetime.now(ZoneInfo("Europe/Moscow")).date().isoformat()
            self.workouts["athlete-a"] = [
                {"id": "workout-a", "date": today, "title": "Свой кросс A"}
            ]
            self.workouts["athlete-b"] = [
                {"id": "workout-b", "date": today, "title": "Свой кросс B"}
            ]
            for user_id, _, athlete in participants:
                own = "Свой кросс A" if athlete == "athlete-a" else "Свой кросс B"
                foreign = "Свой кросс B" if athlete == "athlete-a" else "Свой кросс A"
                text, _ = await self._command(_today, user_id, app)
                self.assertIn(own, text)
                self.assertNotIn(foreign, text)
                self.assertNotIn("access-secret-", text)
                self.assertNotIn("refresh-secret-", text)

            calendar_requests = [
                item
                for item in self.graphql_requests
                if "calendarItems" in item["payload"].get("query", "")
            ]
            self.assertEqual(2, len(calendar_requests))
            for request in calendar_requests:
                self.assertEqual(
                    request["athlete"],
                    request["payload"]["variables"]["request"]["userID"],
                )
                self.assertEqual(
                    f"Bearer {request['token']}",
                    request["headers"].get("authorization"),
                )
                self.assertNotIn("cookie", request["headers"])
                self.assertNotIn("x-session-token", request["headers"])

            await server.close()
            self.servers.remove(server)
            restarted_app, restarted_server = await self._build_app()
            self.assertIsNot(restarted_app, app)
            restarted_store = self._store(restarted_app)
            self.assertEqual(3, len(restarted_store.list_profiles()))
            for user_id, _, athlete in participants:
                profile = restarted_store.get_profile_by_telegram_id(user_id)
                self.assertEqual(profiles[user_id], profile)
                self.assertEqual(
                    connections[user_id],
                    restarted_store.load_connection(profile.id, PROVIDER),
                )
                text, _ = await self._command(_today, user_id, restarted_app)
                own = "Свой кросс A" if athlete == "athlete-a" else "Свой кросс B"
                self.assertIn(own, text)

            app = restarted_app
            server = restarted_server
            self.now = (
                max(
                    self._store(app)
                    .load_connection(profiles[user_id].id, PROVIDER)
                    .expires_at
                    for user_id, _, _ in participants
                )
                + 1
            )
            for user_id, _, athlete in participants:
                profile = self._store(app).get_profile_by_telegram_id(user_id)
                before = self._store(app).load_connection(profile.id, PROVIDER)
                text, _ = await self._command(_today, user_id, app)
                own = "Свой кросс A" if athlete == "athlete-a" else "Свой кросс B"
                self.assertIn(own, text)
                after = self._store(app).load_connection(profile.id, PROVIDER)
                self.assertNotEqual(before.access_token, after.access_token)
                self.assertNotEqual(before.refresh_token, after.refresh_token)
                self.assertEqual(before.version, after.version)
                last_read = [
                    item
                    for item in self.graphql_requests
                    if "calendarItems" in item["payload"].get("query", "")
                ][-1]
                self.assertEqual(after.access_token, last_read["token"])
                self.assertEqual(athlete, last_read["athlete"])
            self.assertGreaterEqual(len(self.refresh_requests), 2)

            for user_id, _, athlete in participants:
                profile = self._store(app).get_profile_by_telegram_id(user_id)
                connection = self._store(app).load_connection(
                    profile.id, PROVIDER
                )
                self.now = max(self.now, connection.expires_at + 1)
                self.revoked_refresh_tokens.add(connection.refresh_token)
                text, _ = await self._command(_today, user_id, app)
                self.assertIn("отозван", text)
                self.assertNotIn("access-secret-", text)
                self.assertNotIn("refresh-secret-", text)
                self.assertIsNone(
                    self._store(app).load_connection(profile.id, PROVIDER)
                )
                reconnected = await self._login(app, server, user_id, athlete)
                self.assertEqual(2, reconnected.version)
                self.assertEqual(athlete, reconnected.external_id)
                text, _ = await self._command(_today, user_id, app)
                own = "Свой кросс A" if athlete == "athlete-a" else "Свой кросс B"
                foreign = "Свой кросс B" if athlete == "athlete-a" else "Свой кросс A"
                self.assertIn(own, text)
                self.assertNotIn(foreign, text)

            self.assertEqual(4, len(self.pkce_checks))
            for athlete, expected, actual in self.pkce_checks:
                self.assertIn(athlete, ("athlete-a", "athlete-b"))
                self.assertEqual(expected, actual)

            for user_id, _, _ in participants:
                text, markup = await self._command(
                    delete_command, user_id, app
                )
                self.assertIn("Удалить профиль Tendura", text)
                self.assertIn("30 дней", text)
                confirm = self._buttons(markup)["Удалить"].callback_data
                text, _ = await self._callback(user_id, app, confirm)
                self.assertIn("Профиль удалён", text)
                profile = self._store(app).get_profile_by_telegram_id(user_id)
                self.assertEqual("deleted", profile.status)
                self.assertIsNotNone(profile.deleted_at)
                self.assertIsNone(
                    self._store(app).load_connection(profile.id, PROVIDER)
                )
                denied, _ = await self._command(_today, user_id, app)
                self.assertIn("Доступ к Tendura не разрешён", denied)

            owner_profile = self._store(app).get_profile_by_telegram_id(OWNER_ID)
            self.assertEqual("active", owner_profile.status)
            self.assertIsNone(
                self._store(app).load_connection(owner_profile.id, PROVIDER)
            )
            raw_db = self.db_path.read_bytes()
            for secret in self.secrets:
                self.assertNotIn(secret.encode("utf-8"), raw_db)

        joined_logs = "\n".join(log_messages)
        for secret in self.secrets:
            self.assertNotIn(secret, joined_logs)
        self.assertNotIn(f"{CALLBACK_PATH}?", joined_logs)


class SqliteBackupRollbackTest(unittest.TestCase):
    def test_backup_and_rollback_on_temp_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "state.sqlite3"
            backup_dir = root / "backup"
            restore_dir = root / "restore"
            backup_dir.mkdir(mode=0o700)
            restore_dir.mkdir(mode=0o700)
            backup = backup_dir / "state.sqlite3"
            restored = restore_dir / "state.sqlite3"

            store = ProfileStore(source, key=KEY, key_version=1)
            profile = store.create_profile(
                2001, "active", "Europe/Moscow", dt_time(7, 0), True
            )
            connection = store.save_connection(
                profile.id,
                PROVIDER,
                "athlete-a",
                access_token="backup-secret-access",
                refresh_token="backup-secret-refresh",
                expires_at=12345.0,
                scopes=SCOPES,
            )
            day = date(2026, 12, 29)
            state = NotificationState(source)
            state.mark_delivered(profile.id, "daily", day)

            with closing(sqlite3.connect(source)) as src, closing(
                sqlite3.connect(backup)
            ) as dst:
                src.backup(dst)
                self.assertEqual(
                    "ok", dst.execute("PRAGMA integrity_check").fetchone()[0]
                )

            store.delete_connection(profile.id, PROVIDER)
            store.set_profile_status(profile.id, "blocked")
            self.assertIsNone(store.load_connection(profile.id, PROVIDER))
            self.assertEqual("blocked", store.get_profile(profile.id).status)

            shutil.copy2(backup, restored)
            restored_store = ProfileStore(restored, key=KEY, key_version=1)
            self.assertEqual(
                profile,
                restored_store.get_profile_by_telegram_id(2001),
            )
            self.assertEqual(
                connection,
                restored_store.load_connection(profile.id, PROVIDER),
            )
            self.assertTrue(
                NotificationState(restored).was_delivered(
                    profile.id, "daily", day
                )
            )
            for payload in (backup, restored):
                raw = payload.read_bytes()
                self.assertNotIn(b"backup-secret-access", raw)
                self.assertNotIn(b"backup-secret-refresh", raw)
                self.assertNotIn(KEY, raw)


if __name__ == "__main__":
    unittest.main()
