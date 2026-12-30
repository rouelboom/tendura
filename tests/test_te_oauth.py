from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from tendura.coros.oauth import CallbackServer
from tendura.core.profiles import ProfileStore
from tendura.training_endurance.client import GET_ME_QUERY, GRAPHQL_URL
from tendura.training_endurance.oauth import (
    DISCOVERY_URL,
    PROVIDER,
    SCOPES,
    STATE_TTL,
    CONFIRMATION_TTL,
    TrainingEnduranceOAuth,
    TrainingEnduranceOAuthConnectionChangedError,
    TrainingEnduranceOAuthError,
    TrainingEnduranceOAuthNotConnectedError,
    TrainingEnduranceOAuthRevokedError,
    TrainingEnduranceOAuthScopeError,
    TrainingEnduranceOAuthTemporaryError,
)

AUTHORIZE_URL = "https://oauth.trainingendurance.com/authorize"
TOKEN_URL = "https://oauth.trainingendurance.com/token"
REDIRECT_URI = "https://bot.example/te/callback"
CLIENT_ID = "registered-client-1"
KEY = b"0123456789abcdef0123456789abcdef"
PROFILE_TELEGRAM_ID = 1001
SCOPE_VALUE = " ".join(SCOPES)


class TeOAuthTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = ProfileStore(
            Path(self.tmp.name) / "state.sqlite3",
            key=KEY,
            key_version=1,
        )
        self.profile = self.store.create_profile(
            PROFILE_TELEGRAM_ID,
            "active",
            "Europe/Moscow",
            time(7, 0),
            True,
        )
        self.now = 1000.0
        self.discovery_calls = 0
        self.discovery_body: dict = {
            "authorization_endpoint": AUTHORIZE_URL,
            "token_endpoint": TOKEN_URL,
        }
        self.token_calls: list[dict[str, str]] = []
        self.token_content_types: list[str] = []
        self.get_me_calls: list[tuple[httpx.Headers, dict]] = []
        self.me_id = "te-user-1"
        self.get_me_override = None
        self.token_handler = self._default_token
        self.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle),
            trust_env=False,
        )
        self.addAsyncCleanup(self.http.aclose)
        self.oauth = self._make_oauth()

    def _make_oauth(self) -> TrainingEnduranceOAuth:
        return TrainingEnduranceOAuth(
            self.store,
            client_id=CLIENT_ID,
            redirect_uri=REDIRECT_URI,
            http=self.http,
            clock=lambda: self.now,
        )

    def _set_profile_status(self, status: str) -> None:
        with closing(sqlite3.connect(Path(self.tmp.name) / "state.sqlite3")) as db:
            db.execute(
                "UPDATE profiles SET status = ? WHERE id = ?",
                (status, self.profile.id),
            )
            db.commit()

    def _default_token(self, form: dict[str, str], request: httpx.Request):
        if form["grant_type"] == "authorization_code":
            return httpx.Response(
                200,
                json={
                    "access_token": "access-1",
                    "refresh_token": "refresh-1",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": SCOPE_VALUE,
                },
                request=request,
            )
        self.fail(f"unexpected grant {form['grant_type']}")

    def _handle(self, request: httpx.Request):
        url = str(request.url)
        if request.method == "GET" and url == DISCOVERY_URL:
            self.discovery_calls += 1
            return httpx.Response(200, json=self.discovery_body, request=request)
        if request.method == "POST" and url == TOKEN_URL:
            self.token_content_types.append(
                request.headers.get("content-type", "")
            )
            form = {
                key: values[-1]
                for key, values in parse_qs(
                    request.content.decode(), keep_blank_values=True
                ).items()
            }
            self.token_calls.append(form)
            return self.token_handler(form, request)
        if request.method == "POST" and url == GRAPHQL_URL:
            body = json.loads(request.content)
            if body.get("query") == GET_ME_QUERY:
                self.get_me_calls.append((request.headers, body))
                if self.get_me_override is not None:
                    return self.get_me_override(request, body)
                return httpx.Response(
                    200,
                    json={"data": {"userInfo": {"id": self.me_id}}},
                    request=request,
                )
        self.fail(f"unexpected request {request.method} {url}")

    async def begin(
        self, *, profile_id: int | None = None, chat_id: int | None = None
    ) -> tuple[str, dict[str, str], str]:
        profile_id = self.profile.id if profile_id is None else profile_id
        chat_id = self.profile.telegram_id if chat_id is None else chat_id
        url = await self.oauth.start(profile_id, chat_id)
        query = {
            key: values[0]
            for key, values in parse_qs(urlsplit(url).query).items()
        }
        return url, query, query["state"]

    async def connect(self) -> None:
        _, query, _ = await self.begin()
        self.assertTrue(
            await self.oauth.callback(query["state"], "auth-code")
        )
        token = await self.oauth.pending_confirmation(
            self.profile.id, self.profile.telegram_id
        )
        self.assertIsNotNone(token)
        self.assertTrue(
            await self.oauth.confirm(
                self.profile.id, self.profile.telegram_id, token
            )
        )

    async def test_successful_login_confirmation_and_refresh(self) -> None:
        url, query, state = await self.begin()

        self.assertTrue(url.startswith(AUTHORIZE_URL + "?"))
        self.assertEqual("code", query["response_type"])
        self.assertEqual(CLIENT_ID, query["client_id"])
        self.assertEqual(REDIRECT_URI, query["redirect_uri"])
        self.assertEqual(SCOPE_VALUE, query["scope"])
        self.assertEqual("consent", query["prompt"])
        self.assertEqual("S256", query["code_challenge_method"])
        self.assertGreaterEqual(len(state), 32)
        self.assertIsNone(
            self.store.load_connection(self.profile.id, PROVIDER)
        )

        self.assertTrue(await self.oauth.callback(state, "auth-code"))
        self.assertIsNone(
            self.store.load_connection(self.profile.id, PROVIDER)
        )
        self.assertEqual(1, len(self.token_calls))
        form = self.token_calls[0]
        self.assertTrue(
            self.token_content_types[0].startswith(
                "application/x-www-form-urlencoded"
            )
        )
        self.assertEqual("authorization_code", form["grant_type"])
        self.assertEqual(CLIENT_ID, form["client_id"])
        self.assertEqual("auth-code", form["code"])
        self.assertEqual(REDIRECT_URI, form["redirect_uri"])
        verifier = form["code_verifier"]
        challenge = (
            base64.urlsafe_b64encode(
                hashlib.sha256(verifier.encode("ascii")).digest()
            )
            .rstrip(b"=")
            .decode("ascii")
        )
        self.assertEqual(challenge, query["code_challenge"])
        self.assertEqual(1, len(self.get_me_calls))
        headers, body = self.get_me_calls[0]
        self.assertEqual("Bearer access-1", headers.get("authorization"))
        self.assertNotIn("x-session-token", headers)
        self.assertNotIn("cookie", headers)
        self.assertEqual({"query": GET_ME_QUERY}, body)

        status = await self.oauth.status(self.profile.id)
        self.assertEqual("awaiting_confirmation", status.state)
        self.assertIsNone(status.connection_version)
        token = await self.oauth.pending_confirmation(
            self.profile.id, self.profile.telegram_id
        )
        self.assertIsNotNone(token)
        self.assertIsNone(
            await self.oauth.pending_confirmation(self.profile.id, 2002)
        )
        self.assertFalse(
            await self.oauth.confirm(self.profile.id, self.profile.telegram_id, "токен")
        )
        self.assertFalse(
            await self.oauth.confirm(self.profile.id, 2002, token)
        )
        self.assertIsNone(
            self.store.load_connection(self.profile.id, PROVIDER)
        )
        self.assertTrue(
            await self.oauth.confirm(
                self.profile.id, self.profile.telegram_id, token
            )
        )
        connection = self.store.load_connection(self.profile.id, PROVIDER)
        self.assertIsNotNone(connection)
        self.assertEqual(PROVIDER, connection.provider)
        self.assertEqual("te-user-1", connection.external_id)
        self.assertEqual(1, connection.version)
        self.assertEqual(4600.0, connection.expires_at)
        self.assertEqual(set(SCOPES), set(connection.scopes))
        self.assertEqual("access-1", connection.access_token)
        self.assertEqual("refresh-1", connection.refresh_token)
        status = await self.oauth.status(self.profile.id)
        self.assertEqual("connected", status.state)
        self.assertEqual(1, status.connection_version)
        self.assertNotIn("access-1", repr(status))
        self.assertNotIn("refresh-1", repr(status))
        self.assertFalse(
            await self.oauth.confirm(
                self.profile.id, self.profile.telegram_id, token
            )
        )
        self.assertFalse(await self.oauth.callback(state, "auth-code"))
        self.assertEqual(1, len(self.token_calls))
        self.assertEqual(1, len(self.get_me_calls))

        def refresh(form, request):
            self.assertEqual("refresh_token", form["grant_type"])
            self.assertEqual(CLIENT_ID, form["client_id"])
            self.assertEqual("refresh-1", form["refresh_token"])
            return httpx.Response(
                200,
                json={
                    "access_token": "access-2",
                    "refresh_token": "refresh-2",
                    "token_type": "Bearer",
                    "expires_in": 7200,
                    "scope": SCOPE_VALUE,
                },
                request=request,
            )

        self.token_handler = refresh
        self.now = 5000.0
        access = await self.oauth.access(self.profile.id)
        self.assertEqual("access-2", access.access_token)
        self.assertEqual(1, access.version)
        self.assertEqual("te-user-1", access.external_id)
        self.assertNotIn("access-2", repr(access))
        self.assertEqual(2, len(self.token_calls))
        self.assertEqual(
            "application/x-www-form-urlencoded",
            self.token_content_types[1].split(";", 1)[0],
        )
        rotated = self.store.load_connection(self.profile.id, PROVIDER)
        self.assertEqual(1, rotated.version)
        self.assertEqual("access-2", rotated.access_token)
        self.assertEqual("refresh-2", rotated.refresh_token)
        self.assertEqual(12200.0, rotated.expires_at)
        self.assertEqual(1, len(self.get_me_calls))

    async def test_refresh_keeps_old_refresh_token_and_scope_when_omitted(self) -> None:
        await self.connect()

        def refresh(form, request):
            return httpx.Response(
                200,
                json={
                    "access_token": "access-2",
                    "token_type": "Bearer",
                    "expires_in": 7200,
                },
                request=request,
            )

        self.token_handler = refresh
        self.now = 5000.0
        access = await self.oauth.access(self.profile.id)
        self.assertEqual("access-2", access.access_token)
        connection = self.store.load_connection(self.profile.id, PROVIDER)
        self.assertEqual("refresh-1", connection.refresh_token)
        self.assertEqual(set(SCOPES), set(connection.scopes))

    async def test_incomplete_scopes_and_invalid_token_response(self) -> None:
        def missing_scope(form, request):
            return httpx.Response(
                200,
                json={
                    "access_token": "access-1",
                    "refresh_token": "refresh-1",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "offline_access profile:read training:read",
                },
                request=request,
            )

        self.token_handler = missing_scope
        _, query, state = await self.begin()
        self.assertFalse(await self.oauth.callback(state, "auth-code"))
        status = await self.oauth.status(self.profile.id)
        self.assertEqual("failed", status.state)
        self.assertIn("training:write", status.error)
        self.assertIsNone(
            self.store.load_connection(self.profile.id, PROVIDER)
        )

        def missing_refresh(form, request):
            return httpx.Response(
                200,
                json={
                    "access_token": "access-1",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": SCOPE_VALUE,
                },
                request=request,
            )

        self.token_handler = missing_refresh
        _, query, state = await self.begin()
        self.assertFalse(await self.oauth.callback(state, "auth-code"))
        status = await self.oauth.status(self.profile.id)
        self.assertEqual("failed", status.state)
        self.assertIn("refresh", status.error)

        def missing_lifetime(form, request):
            return httpx.Response(
                200,
                json={
                    "access_token": "access-1",
                    "refresh_token": "refresh-1",
                    "token_type": "Bearer",
                    "scope": SCOPE_VALUE,
                },
                request=request,
            )

        self.token_handler = missing_lifetime
        _, query, state = await self.begin()
        self.assertFalse(await self.oauth.callback(state, "auth-code"))
        self.assertEqual(
            "failed", (await self.oauth.status(self.profile.id)).state
        )
        self.assertIsNone(
            self.store.load_connection(self.profile.id, PROVIDER)
        )

    async def test_refresh_incomplete_scope_keeps_connection(self) -> None:
        await self.connect()

        def refresh(form, request):
            return httpx.Response(
                200,
                json={
                    "access_token": "access-2",
                    "refresh_token": "refresh-2",
                    "expires_in": 7200,
                    "scope": "offline_access profile:read",
                },
                request=request,
            )

        self.token_handler = refresh
        self.now = 5000.0
        with self.assertRaises(TrainingEnduranceOAuthScopeError) as raised:
            await self.oauth.access(self.profile.id)
        self.assertIn("training:read", str(raised.exception))
        self.assertIn("training:write", str(raised.exception))
        connection = self.store.load_connection(self.profile.id, PROVIDER)
        self.assertEqual("access-1", connection.access_token)
        self.assertEqual("refresh-1", connection.refresh_token)
        self.assertEqual(1, connection.version)

    async def test_denial_expiry_new_login_cancel_and_restart(self) -> None:
        _, query, state = await self.begin()
        self.assertFalse(await self.oauth.callback(state, None))
        self.assertEqual(
            "denied", (await self.oauth.status(self.profile.id)).state
        )
        self.assertEqual([], self.token_calls)

        _, query, state = await self.begin()
        self.now += STATE_TTL
        self.assertFalse(await self.oauth.callback(state, "auth-code"))
        self.assertEqual(
            "expired", (await self.oauth.status(self.profile.id)).state
        )
        self.assertEqual([], self.token_calls)

        self.now = 2000.0
        _, first, first_state = await self.begin()
        self.assertTrue(
            await self.oauth.callback(first_state, "auth-code")
        )
        first_token = await self.oauth.pending_confirmation(
            self.profile.id, self.profile.telegram_id
        )
        _, second, second_state = await self.begin()
        second_token = await self.oauth.pending_confirmation(
            self.profile.id, self.profile.telegram_id
        )
        self.assertNotEqual(first_token, second_token)
        self.assertFalse(
            await self.oauth.confirm(
                self.profile.id, self.profile.telegram_id, first_token
            )
        )
        self.assertFalse(
            await self.oauth.callback(first_state, "auth-code")
        )
        self.assertEqual("pending", (await self.oauth.status(self.profile.id)).state)
        await self.oauth.cancel(self.profile.id)
        self.assertEqual(
            "cancelled", (await self.oauth.status(self.profile.id)).state
        )
        self.assertFalse(
            await self.oauth.callback(second_state, "auth-code")
        )
        self.assertIsNone(
            await self.oauth.pending_confirmation(
                self.profile.id, self.profile.telegram_id
            )
        )
        self.assertIsNone(
            self.store.load_connection(self.profile.id, PROVIDER)
        )
        self.assertEqual(1, len(self.token_calls))

        restarted = self._make_oauth()
        _, query, state = await self.begin()
        self.assertFalse(await restarted.callback(state, "auth-code"))
        self.assertEqual(
            "pending", (await self.oauth.status(self.profile.id)).state
        )

        self.assertTrue(await self.oauth.callback(state, "auth-code"))
        self.now += CONFIRMATION_TTL
        self.assertEqual(
            "expired", (await self.oauth.status(self.profile.id)).state
        )
        token = await self.oauth.pending_confirmation(
            self.profile.id, self.profile.telegram_id
        )
        self.assertIsNone(token)
        self.assertFalse(
            await self.oauth.confirm(
                self.profile.id, self.profile.telegram_id, "old-token"
            )
        )
        self.assertIsNone(
            self.store.load_connection(self.profile.id, PROVIDER)
        )

    async def test_wrong_chat_and_inactive_profile(self) -> None:
        with self.assertRaises(TrainingEnduranceOAuthError):
            await self.begin(chat_id=2002)
        self.assertEqual(
            "none", (await self.oauth.status(self.profile.id)).state
        )
        _, query, state = await self.begin()
        self.assertTrue(await self.oauth.callback(state, "auth-code"))
        token = await self.oauth.pending_confirmation(
            self.profile.id, self.profile.telegram_id
        )
        self.assertFalse(
            await self.oauth.confirm(self.profile.id, 2002, token)
        )
        self.assertIsNone(
            self.store.load_connection(self.profile.id, PROVIDER)
        )
        self.assertTrue(
            await self.oauth.confirm(
                self.profile.id, self.profile.telegram_id, token
            )
        )

        with closing(sqlite3.connect(Path(self.tmp.name) / "state.sqlite3")) as db:
            db.execute(
                "UPDATE profiles SET status = 'blocked' WHERE id = ?",
                (self.profile.id,),
            )
            db.commit()
        with self.assertRaises(TrainingEnduranceOAuthError):
            await self.begin()
        with self.assertRaises(TrainingEnduranceOAuthError):
            await self.oauth.access(self.profile.id)

    async def test_parallel_refresh_and_disconnect_during_refresh(self) -> None:
        self.store.save_connection(
            self.profile.id,
            PROVIDER,
            "te-user-1",
            access_token="old-access",
            refresh_token="old-refresh",
            expires_at=0.0,
            scopes=SCOPES,
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def refresh(form, request):
            entered.set()
            await release.wait()
            return httpx.Response(
                200,
                json={
                    "access_token": "access-2",
                    "refresh_token": "refresh-2",
                    "token_type": "Bearer",
                    "expires_in": 7200,
                    "scope": SCOPE_VALUE,
                },
                request=request,
            )

        self.token_handler = refresh
        first = asyncio.create_task(self.oauth.access(self.profile.id))
        second = asyncio.create_task(self.oauth.access(self.profile.id))
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.sleep(0)
        self.assertEqual(1, len(self.token_calls))
        release.set()
        first_access, second_access = await asyncio.gather(first, second)
        self.assertEqual("access-2", first_access.access_token)
        self.assertEqual("access-2", second_access.access_token)
        self.assertEqual(1, len(self.token_calls))
        connection = self.store.load_connection(self.profile.id, PROVIDER)
        self.assertEqual("access-2", connection.access_token)

        self.store.save_connection(
            self.profile.id,
            PROVIDER,
            "te-user-1",
            access_token="old-access",
            refresh_token="old-refresh",
            expires_at=0.0,
            scopes=SCOPES,
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_refresh(form, request):
            entered.set()
            await release.wait()
            return httpx.Response(
                200,
                json={
                    "access_token": "late-access",
                    "refresh_token": "late-refresh",
                    "token_type": "Bearer",
                    "expires_in": 7200,
                    "scope": SCOPE_VALUE,
                },
                request=request,
            )

        self.token_handler = slow_refresh
        pending = asyncio.create_task(self.oauth.access(self.profile.id))
        await asyncio.wait_for(entered.wait(), 2)
        self.assertTrue(await self.oauth.disconnect(self.profile.id))
        self.assertIsNone(
            self.store.load_connection(self.profile.id, PROVIDER)
        )
        release.set()
        with self.assertRaises(TrainingEnduranceOAuthConnectionChangedError):
            await pending
        self.assertIsNone(
            self.store.load_connection(self.profile.id, PROVIDER)
        )

    async def test_profile_blocked_during_discovery_and_refresh(self) -> None:
        self.store.save_connection(
            self.profile.id,
            PROVIDER,
            "te-user-1",
            access_token="old-access",
            refresh_token="old-refresh",
            expires_at=0.0,
            scopes=SCOPES,
        )
        discovery_entered = asyncio.Event()
        discovery_release = asyncio.Event()

        async def handler(request):
            if request.method == "GET" and str(request.url) == DISCOVERY_URL:
                discovery_entered.set()
                await discovery_release.wait()
                return httpx.Response(
                    200, json=self.discovery_body, request=request
                )
            response = self._handle(request)
            if inspect.isawaitable(response):
                response = await response
            return response

        http = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        )
        self.addAsyncCleanup(http.aclose)
        oauth = TrainingEnduranceOAuth(
            self.store,
            client_id=CLIENT_ID,
            redirect_uri=REDIRECT_URI,
            http=http,
            clock=lambda: self.now,
        )
        pending = asyncio.create_task(oauth.access(self.profile.id))
        await asyncio.wait_for(discovery_entered.wait(), 2)
        self._set_profile_status("blocked")
        discovery_release.set()
        with self.assertRaises(TrainingEnduranceOAuthError):
            await pending
        self.assertEqual([], self.token_calls)
        connection = self.store.load_connection(self.profile.id, PROVIDER)
        self.assertEqual("old-access", connection.access_token)
        self.assertEqual("old-refresh", connection.refresh_token)

        self._set_profile_status("active")
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_refresh(form, request):
            entered.set()
            await release.wait()
            return httpx.Response(
                200,
                json={
                    "access_token": "access-2",
                    "refresh_token": "refresh-2",
                    "token_type": "Bearer",
                    "expires_in": 7200,
                    "scope": SCOPE_VALUE,
                },
                request=request,
            )

        self.token_handler = slow_refresh
        pending = asyncio.create_task(oauth.access(self.profile.id))
        await asyncio.wait_for(entered.wait(), 2)
        self._set_profile_status("blocked")
        release.set()
        with self.assertRaises(TrainingEnduranceOAuthError):
            await pending
        connection = self.store.load_connection(self.profile.id, PROVIDER)
        self.assertEqual("access-2", connection.access_token)
        self.assertEqual("refresh-2", connection.refresh_token)
        self.assertEqual(1, len(self.token_calls))

        self._set_profile_status("active")
        access = await oauth.access(self.profile.id)
        self.assertEqual("access-2", access.access_token)
        self.assertEqual(1, len(self.token_calls))

    async def test_failed_relogin_status_survives_old_connection_refresh(self) -> None:
        await self.connect()

        def missing_scope(form, request):
            return httpx.Response(
                200,
                json={
                    "access_token": "new-access",
                    "refresh_token": "new-refresh",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "offline_access profile:read training:read",
                },
                request=request,
            )

        self.token_handler = missing_scope
        _, query, state = await self.begin()
        self.assertFalse(await self.oauth.callback(state, "auth-code"))
        status = await self.oauth.status(self.profile.id)
        self.assertEqual("failed", status.state)
        self.assertIn("training:write", status.error)
        self.assertEqual(1, status.connection_version)
        connection = self.store.load_connection(self.profile.id, PROVIDER)
        self.assertEqual("access-1", connection.access_token)
        self.assertEqual("refresh-1", connection.refresh_token)

        for _ in range(2):
            _, query, state = await self.begin()
            self.assertFalse(await self.oauth.callback(state, None))
            status = await self.oauth.status(self.profile.id)
            self.assertEqual("denied", status.state)
            self.assertIsNone(status.error)
            self.assertEqual(1, status.connection_version)

        def refresh(form, request):
            return httpx.Response(
                200,
                json={
                    "access_token": "access-2",
                    "refresh_token": "refresh-2",
                    "token_type": "Bearer",
                    "expires_in": 7200,
                    "scope": SCOPE_VALUE,
                },
                request=request,
            )

        self.token_handler = refresh
        self.now = 5000.0
        access = await self.oauth.access(self.profile.id)
        self.assertEqual("access-2", access.access_token)
        status = await self.oauth.status(self.profile.id)
        self.assertEqual("denied", status.state)
        self.assertIsNone(status.error)
        self.assertEqual(1, status.connection_version)

        self.token_handler = missing_scope
        _, query, state = await self.begin()
        self.assertFalse(await self.oauth.callback(state, "auth-code"))
        status = await self.oauth.status(self.profile.id)
        self.assertEqual("failed", status.state)
        self.assertIn("training:write", status.error)
        self.assertEqual(1, status.connection_version)

        self.token_handler = refresh
        self.now = 13000.0
        access = await self.oauth.access(self.profile.id)
        self.assertEqual("access-2", access.access_token)
        status = await self.oauth.status(self.profile.id)
        self.assertEqual("failed", status.state)
        self.assertIn("training:write", status.error)
        self.assertEqual(1, status.connection_version)

        await self.begin()
        status = await self.oauth.status(self.profile.id)
        self.assertEqual("pending", status.state)
        self.assertIsNone(status.error)
        self.assertEqual(1, status.connection_version)

    async def test_stale_refresh_does_not_overwrite_reconnection(self) -> None:
        self.store.save_connection(
            self.profile.id,
            PROVIDER,
            "te-user-1",
            access_token="old-access",
            refresh_token="old-refresh",
            expires_at=0.0,
            scopes=SCOPES,
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_refresh(form, request):
            entered.set()
            await release.wait()
            return httpx.Response(
                200,
                json={
                    "access_token": "late-access",
                    "refresh_token": "late-refresh",
                    "token_type": "Bearer",
                    "expires_in": 7200,
                    "scope": SCOPE_VALUE,
                },
                request=request,
            )

        self.token_handler = slow_refresh
        pending = asyncio.create_task(self.oauth.access(self.profile.id))
        await asyncio.wait_for(entered.wait(), 2)
        self.assertTrue(await self.oauth.disconnect(self.profile.id))
        newer = self.store.save_connection(
            self.profile.id,
            PROVIDER,
            "te-user-1",
            access_token="newer-access",
            refresh_token="newer-refresh",
            expires_at=9999.0,
            scopes=SCOPES,
        )
        release.set()
        with self.assertRaises(TrainingEnduranceOAuthConnectionChangedError):
            await pending
        connection = self.store.load_connection(self.profile.id, PROVIDER)
        self.assertEqual(newer, connection)
        self.assertEqual("newer-access", connection.access_token)

        entered = asyncio.Event()
        release = asyncio.Event()

        async def revoked(form, request):
            entered.set()
            await release.wait()
            return httpx.Response(
                400,
                json={"error": "invalid_grant"},
                request=request,
            )

        self.store.save_connection(
            self.profile.id,
            PROVIDER,
            "te-user-1",
            access_token="old-access",
            refresh_token="old-refresh",
            expires_at=0.0,
            scopes=SCOPES,
        )
        self.token_handler = revoked
        pending = asyncio.create_task(self.oauth.access(self.profile.id))
        await asyncio.wait_for(entered.wait(), 2)
        self.assertTrue(await self.oauth.disconnect(self.profile.id))
        newer = self.store.save_connection(
            self.profile.id,
            PROVIDER,
            "te-user-1",
            access_token="newer-access",
            refresh_token="newer-refresh",
            expires_at=9999.0,
            scopes=SCOPES,
        )
        release.set()
        with self.assertRaises(TrainingEnduranceOAuthConnectionChangedError):
            await pending
        self.assertEqual(
            newer,
            self.store.load_connection(self.profile.id, PROVIDER),
        )

    async def test_refresh_network_failure_and_invalid_grant_are_distinct(self) -> None:
        self.store.save_connection(
            self.profile.id,
            PROVIDER,
            "te-user-1",
            access_token="old-access",
            refresh_token="old-refresh",
            expires_at=0.0,
            scopes=SCOPES,
        )

        def timeout(form, request):
            raise httpx.ReadTimeout("slow")

        self.token_handler = timeout
        with self.assertRaises(TrainingEnduranceOAuthTemporaryError):
            await self.oauth.access(self.profile.id)
        self.assertEqual(1, len(self.token_calls))
        connection = self.store.load_connection(self.profile.id, PROVIDER)
        self.assertEqual("old-access", connection.access_token)
        self.assertEqual("old-refresh", connection.refresh_token)
        self.assertEqual(1, connection.version)
        self.assertEqual(
            "connected", (await self.oauth.status(self.profile.id)).state
        )

        def invalid_grant(form, request):
            return httpx.Response(
                400,
                json={"error": "invalid_grant"},
                request=request,
            )

        self.token_handler = invalid_grant
        with self.assertRaises(TrainingEnduranceOAuthRevokedError):
            await self.oauth.access(self.profile.id)
        self.assertEqual(2, len(self.token_calls))
        self.assertIsNone(
            self.store.load_connection(self.profile.id, PROVIDER)
        )
        status = await self.oauth.status(self.profile.id)
        self.assertEqual("revoked", status.state)
        self.assertIn("заново", status.error)
        with self.assertRaises(TrainingEnduranceOAuthNotConnectedError):
            await self.oauth.access(self.profile.id)
        self.assertEqual(2, len(self.token_calls))

    async def test_discovery_rejects_endpoints_outside_issuer(self) -> None:
        bad = (
            {
                "authorization_endpoint": "http://oauth.trainingendurance.com/authorize",
                "token_endpoint": TOKEN_URL,
            },
            {
                "authorization_endpoint": AUTHORIZE_URL,
                "token_endpoint": "https://evil.example/token",
            },
            {
                "authorization_endpoint": "https://oauth.trainingendurance.com/authorize?x=1",
                "token_endpoint": TOKEN_URL,
            },
            {
                "authorization_endpoint": AUTHORIZE_URL,
                "token_endpoint": "https://oauth.trainingendurance.com.evil/token",
            },
        )
        for body in bad:
            with self.subTest(body=body):
                self.discovery_body = body
                self.oauth = self._make_oauth()
                with self.assertRaises(TrainingEnduranceOAuthError):
                    await self.begin()
                self.assertEqual([], self.token_calls)
                self.assertIsNone(
                    self.store.load_connection(self.profile.id, PROVIDER)
                )

    async def test_new_login_invalidates_callback_waiting_for_exchange(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_exchange(form, request):
            entered.set()
            await release.wait()
            return httpx.Response(
                200,
                json={
                    "access_token": "stale-access",
                    "refresh_token": "stale-refresh",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": SCOPE_VALUE,
                },
                request=request,
            )

        self.token_handler = slow_exchange
        _, first, first_state = await self.begin()
        pending = asyncio.create_task(
            self.oauth.callback(first_state, "auth-code")
        )
        await asyncio.wait_for(entered.wait(), 2)
        _, second, second_state = await self.begin()
        release.set()
        self.assertFalse(await pending)
        self.assertEqual(
            "pending", (await self.oauth.status(self.profile.id)).state
        )
        self.assertIsNone(
            await self.oauth.pending_confirmation(
                self.profile.id, self.profile.telegram_id
            )
        )
        self.assertFalse(await self.oauth.callback(first_state, "auth-code"))
        self.assertEqual(1, len(self.token_calls))
        self.assertIsNone(
            self.store.load_connection(self.profile.id, PROVIDER)
        )

        self.token_handler = self._default_token
        self.assertTrue(
            await self.oauth.callback(second_state, "auth-code")
        )
        token = await self.oauth.pending_confirmation(
            self.profile.id, self.profile.telegram_id
        )
        self.assertTrue(
            await self.oauth.confirm(
                self.profile.id, self.profile.telegram_id, token
            )
        )
        connection = self.store.load_connection(self.profile.id, PROVIDER)
        self.assertEqual("access-1", connection.access_token)

    async def test_callback_server_loopback_and_telegram_redirect(self) -> None:
        _, query, state = await self.begin()
        server = CallbackServer(self.oauth, 0, return_url="tg://resolve?domain=tendura_bot")
        await server.start()
        self.addAsyncCleanup(server.close)
        port = server.server.sockets[0].getsockname()[1]
        self.assertEqual(
            "127.0.0.1", server.server.sockets[0].getsockname()[0]
        )
        path = urlsplit(REDIRECT_URI).path
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            (
                f"GET {path}?state={state}&code=server-code HTTP/1.1\r\n"
                "Host: local\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(), 2)
        writer.close()
        await writer.wait_closed()
        self.assertIn(b"303 See Other", response)
        self.assertIn(b"Location: tg://resolve?domain=tendura_bot\r\n", response)
        self.assertIn(b"Cache-Control: no-store", response)
        self.assertNotIn(b"server-code", response)
        self.assertNotIn(state.encode(), response)
        self.assertEqual(1, len(self.token_calls))

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            f"GET {path}/result HTTP/1.1\r\nHost: local\r\n\r\n".encode()
        )
        await writer.drain()
        page = await asyncio.wait_for(reader.read(), 2)
        writer.close()
        await writer.wait_closed()
        self.assertIn(b"303 See Other", page)
        self.assertIn(b"Location: tg://resolve?domain=tendura_bot\r\n", page)
        page_text = page.decode("utf-8", errors="replace")
        self.assertNotIn("подтвердите привязку", page_text)
        self.assertNotIn("Обработка завершена", page_text)
        self.assertNotIn("access-1", page_text)
        self.assertNotIn("refresh-1", page_text)
        token = await self.oauth.pending_confirmation(
            self.profile.id, self.profile.telegram_id
        )
        self.assertTrue(
            await self.oauth.confirm(
                self.profile.id, self.profile.telegram_id, token
            )
        )
        self.assertIsNotNone(
            self.store.load_connection(self.profile.id, PROVIDER)
        )


if __name__ == "__main__":
    unittest.main()
