from __future__ import annotations

import base64
import hashlib
import re
import sqlite3
import tempfile
import time
import unittest
from collections.abc import Mapping
from contextlib import closing
from datetime import time as dt_time
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from telegram import InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.error import NetworkError, TelegramError

from tendura.config import Settings
from tendura.core.profiles import ProfileStore
from tendura.telegram import accounts
from tendura.telegram.accounts import (
    block_command,
    check_command,
    connect_command,
    delete_command,
    disconnect_command,
    invite_command,
    invite_shared_command,
    notifications_off_command,
    notifications_on_command,
    profile_command,
    revoke_command,
    start_command,
    status_command,
    time_command,
    timezone_command,
    unblock_command,
)
from tendura.telegram.bot import _send_period, build_application
from tendura.training_endurance.client import GRAPHQL_URL
from tendura.training_endurance.oauth import (
    DISCOVERY_URL,
    PROVIDER,
    SCOPES,
    TrainingEnduranceOAuth,
    TrainingEnduranceOAuthError,
)

AUTHORIZE_URL = "https://oauth.trainingendurance.com/authorize"
TOKEN_URL = "https://oauth.trainingendurance.com/token"
REDIRECT_URI = "https://bot.example/te/callback"
CLIENT_ID = "registered-client-1"
KEY = b"0123456789abcdef0123456789abcdef"
SCOPE_VALUE = " ".join(SCOPES)
REAL_ASYNC_CLIENT = httpx.AsyncClient


def _buttons(markup: InlineKeyboardMarkup):
    return {
        button.text: button
        for row in markup.inline_keyboard
        for button in row
    }


class AccountsTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_db = Path(self.tmp.name) / "state.sqlite3"
        self.settings = Settings.from_environ(
            {
                "TENDURA_TELEGRAM_TOKEN": "123:token",
                "TENDURA_ADMIN_TELEGRAM_ID": "1",
                "TENDURA_STATE_DB": str(self.state_db),
                "TENDURA_COROS_OAUTH_FILE": str(Path(self.tmp.name) / "coros.json"),
                "TENDURA_TE_OAUTH_CLIENT_ID": CLIENT_ID,
                "TENDURA_TE_OAUTH_REDIRECT_URI": REDIRECT_URI,
                "TENDURA_TE_OAUTH_CALLBACK_PORT": "8080",
                "TENDURA_TE_OAUTH_KEY": base64.b64encode(KEY).decode("ascii"),
                "TENDURA_TE_OAUTH_KEY_VERSION": "1",
            }
        )
        self.store = ProfileStore(self.state_db, key=KEY, key_version=1)
        self.now = 1000.0
        self.token_requests = 0
        self.http_handler = self._default_http
        self.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self._http), trust_env=False
        )
        self.addAsyncCleanup(self.http.aclose)

    def _http(self, request: httpx.Request):
        return self.http_handler(request)

    def _default_http(self, request: httpx.Request):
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
            self.token_requests += 1
            return httpx.Response(
                200,
                json={
                    "access_token": f"access-{self.token_requests}",
                    "refresh_token": f"refresh-{self.token_requests}",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": SCOPE_VALUE,
                },
                request=request,
            )
        if request.method == "POST" and url.endswith("/graphql"):
            return httpx.Response(
                200,
                json={"data": {"userInfo": {"id": "te-user-1"}}},
                request=request,
            )
        self.fail(f"unexpected request {request.method} {url}")

    def _oauth(self) -> TrainingEnduranceOAuth:
        return TrainingEnduranceOAuth(
            self.store,
            client_id=CLIENT_ID,
            redirect_uri=REDIRECT_URI,
            http=self.http,
            clock=lambda: self.now,
        )

    def _context(
        self,
        *,
        oauth: TrainingEnduranceOAuth | None = None,
        args: tuple[str, ...] = (),
        user_id: int = 1,
        application_user_data: Mapping | None = None,
        bot_data: dict | None = None,
    ):
        data = {"settings": self.settings, "profile_store": self.store}
        if oauth is not None:
            data["te_oauth"] = oauth
        if bot_data:
            data.update(bot_data)
        app_user_data = {} if application_user_data is None else application_user_data
        if user_id not in app_user_data:
            app_user_data[user_id] = {}
        bot = SimpleNamespace(
            username="tendura_bot",
            get_me=AsyncMock(return_value=SimpleNamespace(username="tendura_bot")),
        )
        return SimpleNamespace(
            application=SimpleNamespace(bot_data=data, user_data=app_user_data),
            args=list(args),
            user_data=app_user_data[user_id],
            bot=bot,
        )

    def _message_update(
        self,
        *,
        user_id: int = 1,
        chat_id: int | None = None,
        chat_type: str = "private",
    ):
        message = SimpleNamespace(
            text=None,
            photo=None,
            reply_text=AsyncMock(),
            reply_photo=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_chat=SimpleNamespace(
                id=user_id if chat_id is None else chat_id,
                type=chat_type,
            ),
            effective_message=message,
            callback_query=None,
        )
        return update, message

    def _callback_update(
        self,
        user_id: int,
        data: str,
        *,
        chat_id: int | None = None,
        chat_type: str = "private",
        photo: bool = False,
    ):
        message = SimpleNamespace(
            text=None,
            photo=[object()] if photo else None,
            reply_text=AsyncMock(),
            reply_photo=AsyncMock(),
        )
        query = SimpleNamespace(
            data=data,
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            message=message,
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_chat=SimpleNamespace(
                id=user_id if chat_id is None else chat_id,
                type=chat_type,
            ),
            effective_message=message,
            callback_query=query,
        )
        return update, query

    async def _command(self, handler, context, *, user_id: int = 1):
        update, message = self._message_update(user_id=user_id)
        await handler(update, context)
        call = message.reply_text.await_args
        return call.args[0], call.kwargs.get("reply_markup")

    async def _callback(self, context, user_id: int, data: str, *, photo: bool = False):
        update, query = self._callback_update(user_id, data, photo=photo)
        await accounts._account_callback(update, context)
        call = query.edit_message_text.await_args
        if call is None:
            call = query.message.reply_text.await_args
        return call.args[0], call.kwargs.get("reply_markup"), query

    def _add_profile(self, telegram_id: int):
        token = f"synthetic-profile-token-{telegram_id}"
        self.store.create_invitation(
            token, created_at=self.now, expires_at=self.now + 86400
        )
        claim = self.store.claim_invitation(token, telegram_id, now=self.now)
        self.assertEqual("created", claim.outcome)
        return claim.profile

    async def test_owner_invite_link_is_hashed_one_time_and_revoked(self) -> None:
        with patch("tendura.telegram.accounts.time.time", return_value=1000.0):
            text, _ = await self._command(
                invite_command, self._context(user_id=1)
            )
        match = re.search(
            r"https://t\.me/tendura_bot\?start=([A-Za-z0-9_-]+)", text
        )
        self.assertIsNotNone(match)
        link = match.group(0)
        self.assertNotIn(" ", link)
        token = match.group(1)
        invitation_id = int(re.search(r"№(\d+)", text).group(1))
        self.assertIn("24", text)
        self.assertNotIn(token.encode("utf-8"), self.state_db.read_bytes())
        invitations = self.store.list_invitations()
        self.assertEqual(1, len(invitations))
        self.assertEqual(
            hashlib.sha256(token.encode("utf-8")).hexdigest(),
            invitations[0].token_hash,
        )
        self.assertEqual(1000.0, invitations[0].created_at)
        self.assertEqual(1000.0 + 86400, invitations[0].expires_at)
        self.assertEqual([], self.store.list_profiles())

        text, _ = await self._command(
            invite_command, self._context(user_id=42), user_id=42
        )
        self.assertIn("только владельцу", text)
        self.assertEqual(1, len(self.store.list_invitations()))

        group_update, group_message = self._message_update(
            user_id=1, chat_id=-100, chat_type="group"
        )
        await invite_command(group_update, self._context(user_id=1))
        self.assertIn("личном чате", group_message.reply_text.await_args.args[0])
        self.assertEqual(1, len(self.store.list_invitations()))

        with patch("tendura.telegram.accounts.time.time", return_value=1000.0):
            status_text, _ = await self._command(
                status_command, self._context(user_id=1)
            )
        self.assertIn(f"№{invitation_id}", status_text)
        self.assertIn("активно", status_text)
        self.assertIn("Профилей нет", status_text)

        text, _ = await self._command(
            revoke_command,
            self._context(user_id=1, args=(str(invitation_id),)),
        )
        self.assertIn("отозвано", text)
        self.assertEqual(
            "revoked",
            self.store.claim_invitation(token, 1001, now=1100.0).outcome,
        )
        self.assertIsNone(self.store.get_profile_by_telegram_id(1001))
        text, _ = await self._command(
            revoke_command,
            self._context(user_id=1, args=(str(invitation_id),)),
        )
        self.assertIn("не найдено", text)
        status_text, _ = await self._command(
            status_command, self._context(user_id=1)
        )
        self.assertIn("отозвано", status_text)
        self.assertNotIn(invitations[0].token_hash, status_text)

    async def test_permanent_invite_accepts_users_until_revoked(self) -> None:
        handler = accounts.invite_permanent_command
        denied, _ = await self._command(handler, self._context(user_id=42), user_id=42)
        self.assertIn("только владельцу", denied)
        self.assertEqual([], self.store.list_invitations())

        with patch("tendura.telegram.accounts.time.time", return_value=1000.0):
            text, _ = await self._command(handler, self._context(user_id=1))
        self.assertIn("бессрочно", text)
        token = re.search(r"\?start=([A-Za-z0-9_-]+)", text).group(1)
        invitation = self.store.list_invitations()[0]
        self.assertEqual(float("inf"), invitation.expires_at)

        async def join(user_id):
            reply, _ = await self._command(
                start_command, self._context(user_id=user_id, args=(token,)), user_id=user_id
            )
            return reply

        for user_id in (1001, 1002):
            self.assertEqual(accounts.PRE_CONNECT_GREETING, await join(user_id))
        status, _ = await self._command(status_command, self._context(user_id=1))
        self.assertIn(f"№{invitation.id} — активно, участников: 2, бессрочно", status)
        await self._command(
            revoke_command, self._context(user_id=1, args=(str(invitation.id),))
        )
        self.assertIn("отозвано", await join(1003))
        self.assertIsNotNone(self.store.get_profile_by_telegram_id(1001))

    async def test_owner_shared_invite_link_accepts_many_users_and_revokes(self) -> None:
        with patch("tendura.telegram.accounts.time.time", return_value=1000.0):
            text, _ = await self._command(
                invite_shared_command, self._context(user_id=1)
            )
        match = re.search(
            r"https://t\.me/tendura_bot\?start=([A-Za-z0-9_-]+)", text
        )
        self.assertIsNotNone(match)
        token = match.group(1)
        invitation_id = int(re.search(r"№(\d+)", text).group(1))
        self.assertIn("24", text)
        self.assertIn("Общая", text)
        self.assertNotIn("Одноразовая", text)
        self.assertNotIn(token.encode("utf-8"), self.state_db.read_bytes())
        invitation = self.store.list_invitations()[0]
        self.assertEqual("shared", invitation.kind)
        self.assertEqual(
            hashlib.sha256(token.encode("utf-8")).hexdigest(),
            invitation.token_hash,
        )
        self.assertEqual(1000.0 + 86400, invitation.expires_at)

        text, _ = await self._command(
            invite_shared_command, self._context(user_id=42), user_id=42
        )
        self.assertIn("только владельцу", text)
        self.assertEqual(1, len(self.store.list_invitations()))

        for telegram_id in (1001, 1002):
            with patch("tendura.telegram.accounts.time.time", return_value=1100.0):
                text, markup = await self._command(
                    start_command,
                    self._context(user_id=telegram_id, args=(token,)),
                    user_id=telegram_id,
                )
            self.assertEqual(accounts.PRE_CONNECT_GREETING, text)
            self.assertIsInstance(markup, ReplyKeyboardMarkup)
            self.assertEqual(
                [[accounts.CONNECT_LABEL]],
                [[button.text for button in row] for row in markup.keyboard],
            )
        with patch("tendura.telegram.accounts.time.time", return_value=1200.0):
            repeated_text, _ = await self._command(
                start_command,
                self._context(user_id=1001, args=(token,)),
                user_id=1001,
            )
        self.assertEqual(accounts.PRE_CONNECT_GREETING, repeated_text)
        profiles = [
            profile
            for profile in self.store.list_profiles()
            if profile.telegram_id in (1001, 1002)
        ]
        self.assertEqual({1001, 1002}, {profile.telegram_id for profile in profiles})
        self.assertEqual(2, len(profiles))
        self.assertEqual(2, self.store.list_invitations()[0].claimed_count)

        with patch("tendura.telegram.accounts.time.time", return_value=1200.0):
            status_text, _ = await self._command(
                status_command, self._context(user_id=1)
            )
        self.assertIn(
            f"№{invitation_id} — активно, участников: 2, до ",
            status_text,
        )

        text, _ = await self._command(
            revoke_command,
            self._context(user_id=1, args=(str(invitation_id),)),
        )
        self.assertIn("отозвано", text)
        with patch("tendura.telegram.accounts.time.time", return_value=1300.0):
            new_text, _ = await self._command(
                start_command,
                self._context(user_id=1003, args=(token,)),
                user_id=1003,
            )
        self.assertIn("отозвано", new_text)
        self.assertIsNone(self.store.get_profile_by_telegram_id(1003))

        existing_text, _ = await self._command(
            start_command,
            self._context(user_id=1001),
            user_id=1001,
        )
        self.assertEqual(accounts.PRE_CONNECT_GREETING, existing_text)
        with patch("tendura.telegram.accounts.time.time", return_value=1300.0):
            status_text, _ = await self._command(
                status_command, self._context(user_id=1)
            )
        self.assertIn(
            f"№{invitation_id} — отозвано, участников: 2, до ",
            status_text,
        )

    async def test_start_claims_invitation_and_handles_all_refusals(self) -> None:
        self.store.create_invitation(
            "token-main", created_at=1000.0, expires_at=1000.0 + 86400
        )
        context = self._context(user_id=1001, args=("token-main",))
        with patch("tendura.telegram.accounts.time.time", return_value=1000.0):
            text, markup = await self._command(
                start_command, context, user_id=1001
            )
        self.assertEqual(accounts.PRE_CONNECT_GREETING, text)
        self.assertIsInstance(markup, ReplyKeyboardMarkup)
        self.assertEqual(
            [[accounts.CONNECT_LABEL]],
            [[button.text for button in row] for row in markup.keyboard],
        )
        profile = self.store.get_profile_by_telegram_id(1001)
        self.assertIsNotNone(profile)
        self.assertEqual("active", profile.status)
        self.assertEqual("Europe/Moscow", profile.timezone)
        self.assertEqual(dt_time(7, 0), profile.notification_time)
        self.assertTrue(profile.notifications_enabled)
        self.assertEqual(1001, self.store.list_invitations()[0].claimed_by)

        with patch("tendura.telegram.accounts.time.time", return_value=1100.0):
            repeated_text, repeated_markup = await self._command(
                start_command, context, user_id=1001
            )
        self.assertEqual(accounts.PRE_CONNECT_GREETING, repeated_text)
        self.assertEqual(
            [[accounts.CONNECT_LABEL]],
            [[button.text for button in row] for row in repeated_markup.keyboard],
        )
        self.assertEqual(1, len(self.store.list_profiles()))

        text, _ = await self._command(
            start_command,
            self._context(user_id=1002, args=("token-main",)),
            user_id=1002,
        )
        self.assertIn("уже использовано", text)
        self.assertIsNone(self.store.get_profile_by_telegram_id(1002))

        self.store.create_invitation(
            "token-expired", created_at=1000.0, expires_at=1500.0
        )
        with patch("tendura.telegram.accounts.time.time", return_value=1500.0):
            text, _ = await self._command(
                start_command,
                self._context(user_id=1003, args=("token-expired",)),
                user_id=1003,
            )
        self.assertIn("истёк", text)
        self.assertIsNone(self.store.get_profile_by_telegram_id(1003))

        revoked = self.store.create_invitation(
            "token-revoked", created_at=1000.0, expires_at=2000.0
        )
        self.store.revoke_invitation(revoked.id, now=1100.0)
        text, _ = await self._command(
            start_command,
            self._context(user_id=1004, args=("token-revoked",)),
            user_id=1004,
        )
        self.assertIn("отозвано", text)
        self.assertIsNone(self.store.get_profile_by_telegram_id(1004))

        text, _ = await self._command(
            start_command,
            self._context(user_id=1005, args=("unknown",)),
            user_id=1005,
        )
        self.assertIn("недействительно", text)

        self.store.create_invitation(
            "token-blocked", created_at=1000.0, expires_at=3000.0
        )
        blocked_profile = self.store.claim_invitation(
            "token-blocked", 1006, now=1000.0
        ).profile
        self.store.set_profile_status(blocked_profile.id, "blocked")
        with patch("tendura.telegram.accounts.time.time", return_value=1200.0):
            text, _ = await self._command(
                start_command,
                self._context(user_id=1006, args=("token-blocked",)),
                user_id=1006,
            )
        self.assertIn("заблокирован", text)
        self.store.create_invitation(
            "token-for-blocked", created_at=1000.0, expires_at=3000.0
        )
        with patch("tendura.telegram.accounts.time.time", return_value=1200.0):
            text, _ = await self._command(
                start_command,
                self._context(user_id=1006, args=("token-for-blocked",)),
                user_id=1006,
            )
        self.assertIn("заблокирован", text)
        self.assertIsNone(self.store.list_invitations()[-1].claimed_by)

        self.store.create_invitation(
            "token-deleted", created_at=1000.0, expires_at=3000.0
        )
        deleted_profile = self.store.claim_invitation(
            "token-deleted", 1007, now=1000.0
        ).profile
        self.store.delete_profile_data(deleted_profile.id, deleted_at=1100.0)
        with patch("tendura.telegram.accounts.time.time", return_value=1200.0):
            text, _ = await self._command(
                start_command,
                self._context(user_id=1007, args=("token-deleted",)),
                user_id=1007,
            )
        self.assertIn("удалён", text)
        self.store.create_invitation(
            "token-after-delete", created_at=1000.0, expires_at=3000.0
        )
        with patch("tendura.telegram.accounts.time.time", return_value=1200.0):
            text, _ = await self._command(
                start_command,
                self._context(user_id=1007, args=("token-after-delete",)),
                user_id=1007,
            )
        self.assertIn("удалён", text)
        self.assertIsNone(self.store.list_invitations()[-1].claimed_by)

    async def test_start_and_owner_plain_start_behavior(self) -> None:
        menu = AsyncMock()
        update, _ = self._message_update(user_id=1)
        context = self._context(user_id=1)
        await start_command(update, context, menu_handler=menu)
        menu.assert_awaited_once_with(update, context)
        self.assertEqual([], self.store.list_profiles())

        text, _ = await self._command(
            start_command, self._context(user_id=1001), user_id=1001
        )
        self.assertIn("приглашению", text)
        owner_with_token_text, _ = await self._command(
            start_command,
            self._context(user_id=1, args=("any-token",)),
            user_id=1,
        )
        self.assertIn("не требуется", owner_with_token_text)

    async def test_profile_settings_and_private_chat_only(self) -> None:
        profile = self._add_profile(1001)
        context = self._context(user_id=1001)

        text, markup = await self._command(
            profile_command, context, user_id=1001
        )
        self.assertIn("Europe/Moscow", text)
        self.assertIn("07:00", text)
        self.assertIn("включены", text)
        self.assertIn("не подключён", text)
        self.assertIn("Только чтение", text)
        self.assertIn("Чтение и запись", text)
        self.assertIn("повторный вход", text)
        self.assertNotIn(REDIRECT_URI, text)
        labels = _buttons(markup)
        self.assertIn("Подключить Training Endurance", labels)
        self.assertIn("Проверить подключение", labels)
        self.assertIn("Удалить профиль", labels)

        await self._command(
            time_command,
            self._context(user_id=1001, args=("08:30",)),
            user_id=1001,
        )
        self.assertEqual(
            dt_time(8, 30),
            self.store.get_profile(profile.id).notification_time,
        )
        for bad in (("8:30",), ("25:00",), ("08:60",), ()):
            await self._command(
                time_command,
                self._context(user_id=1001, args=bad),
                user_id=1001,
            )
            self.assertEqual(
                dt_time(8, 30),
                self.store.get_profile(profile.id).notification_time,
            )
        await self._command(
            timezone_command,
            self._context(user_id=1001, args=("UTC",)),
            user_id=1001,
        )
        self.assertEqual("UTC", self.store.get_profile(profile.id).timezone)
        for bad in (("Mars/Base",), ("Europe/Moscow", "extra"), ("",)):
            await self._command(
                timezone_command,
                self._context(user_id=1001, args=bad),
                user_id=1001,
            )
            self.assertEqual("UTC", self.store.get_profile(profile.id).timezone)

        await self._command(
            notifications_off_command, context, user_id=1001
        )
        self.assertFalse(self.store.get_profile(profile.id).notifications_enabled)
        await self._command(
            notifications_on_command, context, user_id=1001
        )
        self.assertTrue(self.store.get_profile(profile.id).notifications_enabled)

        text, _, _ = await self._callback(context, 1001, "ac:notify:off")
        self.assertIn("отключены", text)
        self.assertFalse(self.store.get_profile(profile.id).notifications_enabled)
        text, _, _ = await self._callback(context, 1001, "ac:notify:on")
        self.assertTrue(self.store.get_profile(profile.id).notifications_enabled)

        group_update, group_message = self._message_update(
            user_id=1001, chat_id=-100, chat_type="group"
        )
        await time_command(
            group_update,
            self._context(user_id=1001, args=("09:00",)),
        )
        self.assertIn("личном чате", group_message.reply_text.await_args.args[0])
        self.assertEqual(
            dt_time(8, 30),
            self.store.get_profile(profile.id).notification_time,
        )
        group_update, group_query = self._callback_update(
            1001, "ac:notify:off", chat_id=-100, chat_type="group"
        )
        await accounts._account_callback(group_update, context)
        self.assertIn("личном чате", group_query.edit_message_text.await_args.args[0])
        self.assertTrue(self.store.get_profile(profile.id).notifications_enabled)
        mismatch_update, mismatch_query = self._callback_update(
            1001, "ac:notify:off", chat_id=2002
        )
        await accounts._account_callback(mismatch_update, context)
        self.assertIn(
            "личном чате", mismatch_query.edit_message_text.await_args.args[0]
        )
        self.assertTrue(self.store.get_profile(profile.id).notifications_enabled)

    async def test_oauth_buttons_confirm_only_own_attempt_in_private_chat(self) -> None:
        first_profile = self._add_profile(1001)
        second_profile = self._add_profile(1002)
        oauth = self._oauth()
        context = self._context(oauth=oauth, user_id=1001)

        update, message = self._message_update(user_id=1001)
        await connect_command(update, context)
        photo_call = message.reply_photo.await_args
        self.assertIsNotNone(photo_call)
        text = photo_call.kwargs["caption"]
        markup = photo_call.kwargs["reply_markup"]
        self.assertEqual(
            accounts.PERMISSIONS_IMAGE.read_bytes(),
            photo_call.kwargs["photo"],
        )
        self.assertEqual(
            "Нажмите «Открыть Training Endurance». Выберите права как на фото и "
            "нажмите «Разрешить». Вернитесь в чат и нажмите «Проверить подключение».",
            text,
        )
        self.assertNotIn("Только чтение", text)
        self.assertNotIn("Чтение и запись", text)
        self.assertNotIn(REDIRECT_URI, text)
        self.assertNotIn("access-", text)
        labels = _buttons(markup)
        authorize_url = labels["Открыть Training Endurance"].url
        self.assertTrue(authorize_url.startswith(AUTHORIZE_URL + "?"))
        state = re.search(r"[?&]state=([^&]+)", authorize_url).group(1)
        self.assertNotIn(state, text)
        self.assertEqual("ac:check", labels["Проверить подключение"].callback_data)

        text, _, _ = await self._callback(context, 1001, "ac:check")
        self.assertIn("не завершён", text)

        self.assertTrue(await oauth.callback(state, "auth-code"))
        token = await oauth.pending_confirmation(first_profile.id, 1001)
        self.assertIsNotNone(token)
        confirm_data = f"ac:confirm:{token}"
        self.assertLessEqual(len(confirm_data.encode("utf-8")), 64)
        self.assertNotIn(token, text)

        non_ascii_data = confirm_data.rsplit(":", 1)[0] + ":токен"
        text, _, _ = await self._callback(context, 1001, non_ascii_data)
        self.assertIn("недействительно", text)
        self.assertIsNone(
            self.store.load_connection(first_profile.id, PROVIDER)
        )

        foreign_update, foreign_query = self._callback_update(1002, confirm_data)
        await accounts._account_callback(
            foreign_update, self._context(oauth=oauth, user_id=1002)
        )
        self.assertIn(
            "недействительно", foreign_query.edit_message_text.await_args.args[0]
        )
        self.assertIsNone(
            self.store.load_connection(first_profile.id, PROVIDER)
        )
        self.assertIsNone(
            self.store.load_connection(second_profile.id, PROVIDER)
        )

        group_update, group_query = self._callback_update(
            1001, confirm_data, chat_id=-100, chat_type="group"
        )
        await accounts._account_callback(group_update, context)
        self.assertIn(
            "личном чате", group_query.edit_message_text.await_args.args[0]
        )
        self.assertIsNone(
            self.store.load_connection(first_profile.id, PROVIDER)
        )

        context.user_data["comment_draft"] = "synthetic-draft"
        context.user_data["feedback_draft"] = "synthetic-draft"
        text, markup, _ = await self._callback(context, 1001, confirm_data)
        self.assertIn("✅ Training Endurance успешно подключён!", text)
        self.assertIn("/profile", text)
        self.assertIsInstance(markup, ReplyKeyboardMarkup)
        self.assertEqual(
            [list(row) for row in accounts.PARTICIPANT_MENU_LAYOUT]
            + [[accounts.RECONNECT_LABEL, accounts.CHECK_LABEL]],
            [[button.text for button in row] for row in markup.keyboard],
        )
        self.assertEqual({}, context.user_data)
        connection = self.store.load_connection(first_profile.id, PROVIDER)
        self.assertIsNotNone(connection)
        self.assertEqual("access-1", connection.access_token)
        self.assertEqual("refresh-1", connection.refresh_token)
        self.assertIsNone(
            self.store.load_connection(second_profile.id, PROVIDER)
        )

        text, _, _ = await self._callback(context, 1001, confirm_data)
        self.assertIn("недействительно", text)
        self.assertEqual(1, connection.version)

        update, message = self._message_update(user_id=1001)
        await connect_command(update, context)
        second_markup = message.reply_photo.await_args.kwargs["reply_markup"]
        second_url = _buttons(second_markup)["Открыть Training Endurance"].url
        second_state = re.search(r"[?&]state=([^&]+)", second_url).group(1)
        self.assertTrue(await oauth.callback(second_state, "auth-code"))
        text, _, _ = await self._callback(context, 1001, confirm_data)
        self.assertIn("недействительно", text)
        self.assertEqual(
            1, self.store.load_connection(first_profile.id, PROVIDER).version
        )

        second_token = await oauth.pending_confirmation(first_profile.id, 1001)
        self.assertIsNotNone(second_token)
        context.user_data["comment_draft"] = "synthetic-draft"
        text, check_markup, query = await self._callback(
            context, 1001, "ac:check", photo=True
        )
        self.assertIn("✅ Training Endurance успешно подключён!", text)
        self.assertIsInstance(check_markup, ReplyKeyboardMarkup)
        self.assertEqual(
            ["Подключить TE повторно", "Проверить подключение с TE"],
            [button.text for button in check_markup.keyboard[-1]],
        )
        query.edit_message_text.assert_not_awaited()
        self.assertEqual({}, context.user_data)
        self.assertIsNone(await oauth.pending_confirmation(first_profile.id, 1001))
        self.assertEqual(
            2, self.store.load_connection(first_profile.id, PROVIDER).version
        )
        text, _, _ = await self._callback(
            context, 1001, f"ac:confirm:{second_token}"
        )
        self.assertIn("недействительно", text)
        self.assertEqual(
            2, self.store.load_connection(first_profile.id, PROVIDER).version
        )

    async def test_connect_falls_back_to_text_when_photo_fails(self) -> None:
        self._add_profile(1001)
        oauth = self._oauth()
        context = self._context(oauth=oauth, user_id=1001)
        profile = self.store.get_profile_by_telegram_id(1001)
        for error in (TelegramError("photo error"), OSError("photo error")):
            update, message = self._message_update(user_id=1001)
            message.reply_photo = AsyncMock(side_effect=error)
            await connect_command(update, context)
            call = message.reply_text.await_args
            self.assertIsNotNone(call)
            self.assertIn("как на фото", call.args[0])
            self.assertIn("Только чтение", call.args[0])
            self.assertIn("Чтение и запись", call.args[0])
            labels = _buttons(call.kwargs["reply_markup"])
            self.assertIn("Открыть Training Endurance", labels)
            self.assertEqual(
                "ac:check", labels["Проверить подключение"].callback_data
            )
            self.assertEqual("pending", (await oauth.status(profile.id)).state)

        update, message = self._message_update(user_id=1001)
        message.reply_photo = AsyncMock(side_effect=TelegramError("photo error"))
        message.reply_text = AsyncMock(side_effect=TelegramError("text error"))
        await connect_command(update, context)
        self.assertEqual("cancelled", (await oauth.status(profile.id)).state)

    async def test_check_callback_network_error_still_confirms(self) -> None:
        profile = self._add_profile(1001)
        oauth = self._oauth()
        context = self._context(oauth=oauth, user_id=1001)
        update, message = self._message_update(user_id=1001)
        await connect_command(update, context)
        authorize_url = _buttons(
            message.reply_photo.await_args.kwargs["reply_markup"]
        )["Открыть Training Endurance"].url
        state = re.search(r"[?&]state=([^&]+)", authorize_url).group(1)
        self.assertTrue(await oauth.callback(state, "auth-code"))

        update, query = self._callback_update(1001, "ac:check")
        query.answer = AsyncMock(side_effect=NetworkError("connect error"))
        await accounts._account_callback(update, context)
        call = query.message.reply_text.await_args
        self.assertIsNotNone(call)
        query.edit_message_text.assert_not_awaited()
        self.assertIn("✅ Training Endurance успешно подключён!", call.args[0])
        markup = call.kwargs.get("reply_markup")
        self.assertIsInstance(markup, ReplyKeyboardMarkup)
        self.assertEqual(
            ["Подключить TE повторно", "Проверить подключение с TE"],
            [button.text for button in markup.keyboard[-1]],
        )
        self.assertEqual(1, self.token_requests)
        self.assertIsNotNone(
            self.store.load_connection(profile.id, PROVIDER)
        )

    async def test_oauth_denial_and_failed_check_do_not_show_secrets(self) -> None:
        self._add_profile(1001)
        oauth = self._oauth()
        context = self._context(oauth=oauth, user_id=1001)
        update, message = self._message_update(user_id=1001)
        await connect_command(update, context)
        authorize_url = _buttons(
            message.reply_photo.await_args.kwargs["reply_markup"]
        )["Открыть Training Endurance"].url
        state = re.search(r"[?&]state=([^&]+)", authorize_url).group(1)
        self.assertFalse(await oauth.callback(state, None))
        denied_text, _, _ = await self._callback(context, 1001, "ac:check")
        self.assertIn("не предоставлен", denied_text)
        self.assertNotIn("access-", denied_text)
        self.assertNotIn("refresh-", denied_text)
        self.assertNotIn(REDIRECT_URI, denied_text)

        def missing_scope(request: httpx.Request):
            if request.method == "GET" and str(request.url) == DISCOVERY_URL:
                return httpx.Response(
                    200,
                    json={
                        "authorization_endpoint": AUTHORIZE_URL,
                        "token_endpoint": TOKEN_URL,
                    },
                    request=request,
                )
            return httpx.Response(
                200,
                json={
                    "access_token": "synthetic-private-access",
                    "refresh_token": "synthetic-private-refresh",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "offline_access profile:read training:read",
                },
                request=request,
            )

        self.http_handler = missing_scope
        update, message = self._message_update(user_id=1001)
        await connect_command(update, context)
        second_url = _buttons(
            message.reply_photo.await_args.kwargs["reply_markup"]
        )["Открыть Training Endurance"].url
        second_state = re.search(r"[?&]state=([^&]+)", second_url).group(1)
        self.assertFalse(await oauth.callback(second_state, "code"))
        failed_text, _, _ = await self._callback(context, 1001, "ac:check")
        self.assertIn("Не удалось", failed_text)
        for secret in ("synthetic-private-access", "synthetic-private-refresh"):
            self.assertNotIn(secret, failed_text)

    async def test_check_connected_reads_te_profile_and_hides_errors(self) -> None:
        profile = self._add_profile(1001)
        self.store.save_connection(
            profile.id,
            PROVIDER,
            "te-user-1",
            access_token="synthetic-access-check",
            refresh_token="synthetic-refresh-check",
            expires_at=self.now + 3600.0,
            scopes=SCOPES,
        )
        oauth = self._oauth()
        context = self._context(oauth=oauth, user_id=1001)
        requests: list[httpx.Request] = []
        me_id = {"value": "te-user-1"}
        fail = {"value": False}

        def handler(request: httpx.Request):
            if request.method == "POST" and str(request.url) == GRAPHQL_URL:
                requests.append(request)
                if fail["value"]:
                    return httpx.Response(500, request=request)
                return httpx.Response(
                    200,
                    json={"data": {"userInfo": {"id": me_id["value"]}}},
                    request=request,
                )
            return self._default_http(request)

        self.http_handler = handler

        def factory(*args, **kwargs):
            return REAL_ASYNC_CLIENT(
                transport=httpx.MockTransport(self._http), trust_env=False
            )

        with patch(
            "tendura.training_endurance.client.httpx.AsyncClient",
            side_effect=factory,
        ):
            text, markup, _ = await self._callback(context, 1001, "ac:check")
            self.assertEqual("Training Endurance подключён.", text)
            self.assertIsInstance(markup, ReplyKeyboardMarkup)
            self.assertEqual(
                ["Подключить TE повторно", "Проверить подключение с TE"],
                [button.text for button in markup.keyboard[-1]],
            )
            self.assertEqual(1, len(requests))
            self.assertEqual(
                "Bearer synthetic-access-check",
                requests[0].headers.get("authorization"),
            )
            self.assertIn("userInfo", requests[0].content.decode())

            me_id["value"] = "foreign-te-user"
            text, _, _ = await self._callback(context, 1001, "ac:check")
            self.assertIn("не совпадает", text)
            for value in (
                "te-user-1",
                "foreign-te-user",
                "synthetic-access-check",
                "synthetic-refresh-check",
            ):
                self.assertNotIn(value, text)

            fail["value"] = True
            text, _, _ = await self._callback(context, 1001, "ac:check")
            self.assertIn("Не удалось проверить подключение", text)
            for value in ("synthetic-access-check", "synthetic-refresh-check"):
                self.assertNotIn(value, text)

    async def test_reconnect_attempt_states_do_not_report_old_connection(
        self,
    ) -> None:
        profile = self._add_profile(1001)
        self.store.save_connection(
            profile.id,
            PROVIDER,
            "te-user-1",
            access_token="synthetic-old-access",
            refresh_token="synthetic-old-refresh",
            expires_at=self.now + 3600.0,
            scopes=SCOPES,
        )
        expected = (
            ("pending", "Вход ещё не завершён"),
            ("denied", "не предоставлен"),
            ("failed", "Не удалось подключить"),
            ("expired", "Срок входа истёк"),
            ("cancelled", "Подключение отменено"),
        )
        for state_name, expected_text in expected:
            self.now = 1000.0
            oauth = self._oauth()
            context = self._context(oauth=oauth, user_id=1001)
            update, message = self._message_update(user_id=1001)
            await connect_command(update, context)
            authorize_url = _buttons(
                message.reply_photo.await_args.kwargs["reply_markup"]
            )["Открыть Training Endurance"].url
            state = re.search(r"[?&]state=([^&]+)", authorize_url).group(1)
            if state_name == "denied":
                self.assertFalse(await oauth.callback(state, None))
            elif state_name == "failed":
                def failed(request: httpx.Request):
                    if (
                        request.method == "POST"
                        and str(request.url) == TOKEN_URL
                    ):
                        return httpx.Response(
                            400,
                            json={"error": "invalid_request"},
                            request=request,
                        )
                    return self._default_http(request)

                self.http_handler = failed
                self.assertFalse(await oauth.callback(state, "synthetic-code"))
                self.http_handler = self._default_http
            elif state_name == "expired":
                self.now = 1600.0
            elif state_name == "cancelled":
                await oauth.cancel(profile.id)
            text, _, _ = await self._callback(context, 1001, "ac:check")
            self.assertIn(expected_text, text)
            self.assertNotIn("Training Endurance подключён.", text)
            self.assertEqual(
                1, self.store.load_connection(profile.id, PROVIDER).version
            )

    async def test_existing_connection_check_uses_active_connection(self) -> None:
        profile = self._add_profile(1001)
        self.store.save_connection(
            profile.id,
            PROVIDER,
            "te-user-1",
            access_token="synthetic-old-access",
            refresh_token="synthetic-old-refresh",
            expires_at=self.now + 3600.0,
            scopes=SCOPES,
        )
        oauth = self._oauth()
        context = self._context(oauth=oauth, user_id=1001)
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request):
            if request.method == "POST" and str(request.url) == GRAPHQL_URL:
                requests.append(request)
                return httpx.Response(
                    200,
                    json={"data": {"userInfo": {"id": "te-user-1"}}},
                    request=request,
                )
            return self._default_http(request)

        self.http_handler = handler

        def factory(*args, **kwargs):
            return REAL_ASYNC_CLIENT(
                transport=httpx.MockTransport(self._http), trust_env=False
            )

        update, message = self._message_update(user_id=1001)
        await connect_command(update, context)
        authorize_url = _buttons(
            message.reply_photo.await_args.kwargs["reply_markup"]
        )["Открыть Training Endurance"].url
        state = re.search(r"[?&]state=([^&]+)", authorize_url).group(1)

        async def check() -> None:
            update, message = self._message_update(user_id=1001)
            await check_command(update, context)
            self.assertEqual(
                "Training Endurance подключён.",
                message.reply_text.await_args.args[0],
            )
            self.assertIsInstance(
                message.reply_text.await_args.kwargs["reply_markup"],
                ReplyKeyboardMarkup,
            )

        with patch(
            "tendura.training_endurance.client.httpx.AsyncClient",
            side_effect=factory,
        ):
            await check()
            self.assertEqual(1, len(requests))
            self.assertEqual(
                "Bearer synthetic-old-access",
                requests[0].headers.get("authorization"),
            )
            self.assertTrue(await oauth.callback(state, "auth-code"))
            token = await oauth.pending_confirmation(profile.id, 1001)
            self.assertIsNotNone(token)
            await check()
            self.assertEqual(
                "Bearer synthetic-old-access",
                requests[-1].headers.get("authorization"),
            )
            self.assertEqual(
                token, await oauth.pending_confirmation(profile.id, 1001)
            )

        old_requests = [
            request
            for request in requests
            if request.headers.get("authorization")
            == "Bearer synthetic-old-access"
        ]
        self.assertEqual(2, len(old_requests))
        connection = self.store.load_connection(profile.id, PROVIDER)
        self.assertEqual(1, connection.version)
        self.assertEqual("synthetic-old-access", connection.access_token)

    async def test_block_cancels_attempt_clears_drafts_and_blocks_access(self) -> None:
        profile = self._add_profile(1001)
        self.store.save_connection(
            profile.id,
            PROVIDER,
            "te-user-1",
            access_token="synthetic-access-block",
            refresh_token="synthetic-refresh-block",
            expires_at=self.now + 3600.0,
            scopes=SCOPES,
        )
        oauth = self._oauth()
        await oauth.start(profile.id, 1001)
        app_user_data = {
            1: {"comment_draft": "owner-draft"},
            1001: {
                "comment_draft": "target-comment",
                "feedback_draft": "target-feedback",
            },
        }
        app_user_data_view = MappingProxyType(app_user_data)
        target_context = self._context(
            oauth=oauth,
            user_id=1001,
            application_user_data=app_user_data_view,
        )
        _, markup = await self._command(
            delete_command, target_context, user_id=1001
        )
        delete_yes = _buttons(markup)["Удалить"].callback_data
        self.assertTrue(delete_yes.startswith("ac:delete_yes:"))
        self.assertEqual(3, len(app_user_data[1001]))
        text, _ = await self._command(
            block_command,
            self._context(
                user_id=1,
                args=("1001",),
                oauth=oauth,
                application_user_data=app_user_data_view,
            ),
            user_id=1,
        )
        self.assertIn("заблокирован", text)
        self.assertEqual("blocked", self.store.get_profile(profile.id).status)
        self.assertIsNone(await oauth.pending_confirmation(profile.id, 1001))
        self.assertEqual("cancelled", (await oauth.status(profile.id)).state)
        self.assertEqual({}, app_user_data[1001])
        self.assertEqual({"comment_draft": "owner-draft"}, app_user_data[1])

        text, _ = await self._command(
            profile_command,
            self._context(oauth=oauth, user_id=1001),
            user_id=1001,
        )
        self.assertIn("заблокирован", text)
        text, _, _ = await self._callback(
            self._context(oauth=oauth, user_id=1001), 1001, "ac:connect"
        )
        self.assertIn("заблокирован", text)
        self.assertEqual("cancelled", (await oauth.status(profile.id)).state)

        get_workouts = AsyncMock()
        update, message = self._message_update(user_id=1001)
        await _send_period(
            update,
            self._context(
                oauth=oauth,
                user_id=1001,
                bot_data={"get_workouts": get_workouts},
            ),
            [],
        )
        self.assertIn("не разрешён", message.reply_text.await_args.args[0])
        get_workouts.execute.assert_not_awaited()

        text, _ = await self._command(
            unblock_command,
            self._context(user_id=1, args=("1001",), oauth=oauth),
            user_id=1,
        )
        self.assertIn("разблокирован", text)
        self.assertEqual("active", self.store.get_profile(profile.id).status)
        text, _, _ = await self._callback(target_context, 1001, delete_yes)
        self.assertIn("недействительно", text)
        self.assertEqual("active", self.store.get_profile(profile.id).status)

    async def test_disconnect_confirmation_deletes_secrets_and_cancels_attempt(self) -> None:
        profile = self._add_profile(1001)
        self.store.save_connection(
            profile.id,
            PROVIDER,
            "te-user-1",
            access_token="synthetic-access-disconnect",
            refresh_token="synthetic-refresh-disconnect",
            expires_at=self.now + 3600.0,
            scopes=SCOPES,
        )
        oauth = self._oauth()
        await oauth.start(profile.id, 1001)
        app_user_data = {
            1001: {
                "comment_draft": "draft-comment",
                "feedback_draft": "draft-feedback",
            }
        }
        context = self._context(
            oauth=oauth,
            user_id=1001,
            application_user_data=app_user_data,
        )
        text, markup = await self._command(
            disconnect_command, context, user_id=1001
        )
        self.assertIn("Отключить Training Endurance", text)
        labels = _buttons(markup)
        confirm_data = labels["Отключить"].callback_data
        cancel_data = labels["Отмена"].callback_data
        self.assertTrue(confirm_data.startswith("ac:disconnect_yes:"))
        self.assertTrue(cancel_data.startswith("ac:disconnect_no:"))
        self.assertLessEqual(len(confirm_data.encode("utf-8")), 64)
        self.assertLessEqual(len(cancel_data.encode("utf-8")), 64)
        self.assertIsNotNone(self.store.load_connection(profile.id, PROVIDER))

        text, _, _ = await self._callback(context, 1001, "ac:disconnect_yes")
        self.assertIn("недействительно", text)
        self.assertIsNotNone(self.store.load_connection(profile.id, PROVIDER))

        text, _, _ = await self._callback(context, 1001, cancel_data)
        self.assertIn("отменено", text)
        self.assertIsNotNone(self.store.load_connection(profile.id, PROVIDER))
        text, _, _ = await self._callback(context, 1001, confirm_data)
        self.assertIn("недействительно", text)
        self.assertIsNotNone(self.store.load_connection(profile.id, PROVIDER))

        _, markup = await self._command(
            disconnect_command, context, user_id=1001
        )
        confirm_data = _buttons(markup)["Отключить"].callback_data
        text, markup, _ = await self._callback(context, 1001, confirm_data)
        self.assertIn("отключён", text)
        self.assertIsInstance(markup, ReplyKeyboardMarkup)
        self.assertEqual(
            [[accounts.CONNECT_LABEL]],
            [[button.text for button in row] for row in markup.keyboard],
        )
        self.assertIsNone(self.store.load_connection(profile.id, PROVIDER))
        self.assertEqual({}, app_user_data[1001])
        self.assertIsNone(await oauth.pending_confirmation(profile.id, 1001))
        with closing(sqlite3.connect(self.state_db)) as db:
            self.assertEqual(
                [(0,)],
                db.execute(
                    "SELECT COUNT(*) FROM connections WHERE profile_id = ?",
                    (profile.id,),
                ).fetchall(),
            )
        text, _, _ = await self._callback(context, 1001, confirm_data)
        self.assertIn("недействительно", text)

    async def test_delete_flow_confirms_and_clears_secrets_and_drafts(self) -> None:
        profile = self._add_profile(1001)
        self.store.save_connection(
            profile.id,
            PROVIDER,
            "te-user-1",
            access_token="synthetic-access-delete",
            refresh_token="synthetic-refresh-delete",
            expires_at=self.now + 3600.0,
            scopes=SCOPES,
        )
        oauth = self._oauth()
        await oauth.start(profile.id, 1001)
        app_user_data = {
            1001: {
                "comment_draft": "draft-comment",
                "feedback_draft": "draft-feedback",
            }
        }
        context = self._context(
            oauth=oauth,
            user_id=1001,
            application_user_data=app_user_data,
        )
        text, markup = await self._command(delete_command, context, user_id=1001)
        self.assertIn("Удалить профиль", text)
        self.assertIn("30 дней", text)
        labels = _buttons(markup)
        confirm_data = labels["Удалить"].callback_data
        cancel_data = labels["Отмена"].callback_data
        self.assertTrue(confirm_data.startswith("ac:delete_yes:"))
        self.assertTrue(cancel_data.startswith("ac:delete_no:"))
        self.assertIsNotNone(self.store.load_connection(profile.id, PROVIDER))

        text, _, _ = await self._callback(context, 1001, cancel_data)
        self.assertIn("отменено", text)
        self.assertEqual("active", self.store.get_profile(profile.id).status)
        text, _, _ = await self._callback(context, 1001, confirm_data)
        self.assertIn("недействительно", text)
        self.assertEqual("active", self.store.get_profile(profile.id).status)

        _, markup = await self._command(delete_command, context, user_id=1001)
        confirm_data = _buttons(markup)["Удалить"].callback_data
        text, _, _ = await self._callback(context, 1001, confirm_data)
        self.assertIn("удалён", text)
        deleted = self.store.get_profile(profile.id)
        self.assertEqual("deleted", deleted.status)
        self.assertIsNotNone(deleted.deleted_at)
        self.assertIsNone(self.store.load_connection(profile.id, PROVIDER))
        self.assertEqual({}, app_user_data[1001])
        self.assertIsNone(await oauth.pending_confirmation(profile.id, 1001))
        with self.assertRaises(TrainingEnduranceOAuthError):
            await oauth.access(profile.id)

        text, _ = await self._command(
            profile_command, context, user_id=1001
        )
        self.assertIn("удалён", text)
        text, _, _ = await self._callback(context, 1001, confirm_data)
        self.assertIn("удалён", text)

    async def test_account_confirmation_is_bound_to_latest_request_and_connection(self) -> None:
        profile = self._add_profile(1001)
        self.store.save_connection(
            profile.id,
            PROVIDER,
            "te-user-1",
            access_token="synthetic-access-bound",
            refresh_token="synthetic-refresh-bound",
            expires_at=self.now + 3600.0,
            scopes=SCOPES,
        )
        oauth = self._oauth()
        context = self._context(oauth=oauth, user_id=1001)

        _, first_markup = await self._command(
            disconnect_command, context, user_id=1001
        )
        first_yes = _buttons(first_markup)["Отключить"].callback_data
        _, second_markup = await self._command(
            disconnect_command, context, user_id=1001
        )
        second_yes = _buttons(second_markup)["Отключить"].callback_data
        self.assertNotEqual(first_yes, second_yes)
        text, _, _ = await self._callback(context, 1001, first_yes)
        self.assertIn("недействительно", text)
        self.assertIsNotNone(self.store.load_connection(profile.id, PROVIDER))
        text, _, _ = await self._callback(
            context, 1001, _buttons(second_markup)["Отмена"].callback_data
        )
        self.assertIn("отменено", text)

        _, delete_markup = await self._command(
            delete_command, context, user_id=1001
        )
        delete_yes = _buttons(delete_markup)["Удалить"].callback_data
        self.store.save_connection(
            profile.id,
            PROVIDER,
            "te-user-1",
            access_token="synthetic-access-reconnected",
            refresh_token="synthetic-refresh-reconnected",
            expires_at=self.now + 7200.0,
            scopes=SCOPES,
        )
        text, _, _ = await self._callback(context, 1001, delete_yes)
        self.assertIn("недействительно", text)
        self.assertEqual("active", self.store.get_profile(profile.id).status)

        _, delete_markup = await self._command(
            delete_command, context, user_id=1001
        )
        delete_yes = _buttons(delete_markup)["Удалить"].callback_data
        update, message = self._message_update(user_id=1001)
        await connect_command(update, context)
        text, _, _ = await self._callback(context, 1001, delete_yes)
        self.assertIn("недействительно", text)
        self.assertEqual("active", self.store.get_profile(profile.id).status)

        with patch("tendura.telegram.accounts.time.time", return_value=self.now):
            _, delete_markup = await self._command(
                delete_command, context, user_id=1001
            )
        delete_yes = _buttons(delete_markup)["Удалить"].callback_data
        with patch(
            "tendura.telegram.accounts.time.time",
            return_value=self.now + accounts.CONFIRMATION_TTL + 1,
        ):
            text, _, _ = await self._callback(context, 1001, delete_yes)
        self.assertIn("недействительно", text)
        self.assertEqual("active", self.store.get_profile(profile.id).status)

    async def test_status_splits_long_lists_across_messages(self) -> None:
        profiles = [self._add_profile(1000 + index) for index in range(50)]
        invitations = self.store.list_invitations()
        self.assertEqual(50, len(invitations))
        update, message = self._message_update(user_id=1)
        with patch("tendura.telegram.accounts.time.time", return_value=self.now):
            await status_command(update, self._context(user_id=1))
        texts = [call.args[0] for call in message.reply_text.await_args_list]
        self.assertGreater(len(texts), 1)
        self.assertTrue(all(len(text) <= 4096 for text in texts))
        lines = [line for text in texts for line in text.splitlines()]
        for profile in profiles:
            self.assertIn(
                f"ID {profile.id}, Telegram {profile.telegram_id} — активен, "
                "Europe/Moscow, 07:00, уведомления вкл",
                lines,
            )
        for invitation in invitations:
            self.assertTrue(
                any(
                    line.startswith(f"№{invitation.id} — использовано, до ")
                    for line in lines
                )
            )
        self.assertEqual(50, sum(line.startswith("ID ") for line in lines))
        self.assertEqual(50, sum(line.startswith("№") for line in lines))

    async def test_deleted_profiles_are_purged_after_30_days(self) -> None:
        profile = self._add_profile(1001)
        self.store.save_connection(
            profile.id,
            PROVIDER,
            "te-user-1",
            access_token="synthetic-access-retention",
            refresh_token="synthetic-refresh-retention",
            expires_at=self.now + 3600.0,
            scopes=SCOPES,
        )
        self.store.delete_profile_data(
            profile.id, deleted_at=time.time() - 31 * 86400
        )
        self.assertIsNone(self.store.load_connection(profile.id, PROVIDER))
        recent = self._add_profile(1002)
        self.store.delete_profile_data(recent.id, deleted_at=time.time() - 86400)

        await accounts._cleanup_job(
            SimpleNamespace(
                application=SimpleNamespace(
                    bot_data={"profile_store": self.store}
                )
            )
        )
        self.assertIsNone(self.store.get_profile(profile.id))
        self.assertIsNotNone(self.store.get_profile(recent.id))

    async def test_startup_cleans_old_deleted_profiles_and_schedules_daily_job(self) -> None:
        old = self._add_profile(3001)
        self.store.delete_profile_data(old.id, deleted_at=time.time() - 31 * 86400)
        recent = self._add_profile(3002)
        self.store.delete_profile_data(recent.id, deleted_at=time.time() - 86400)

        application = build_application(self.settings)
        self.assertIsNone(self.store.get_profile(old.id))
        self.assertIsNotNone(self.store.get_profile(recent.id))
        self.assertIn(
            "account-cleanup",
            {job.name for job in application.job_queue.jobs()},
        )


if __name__ == "__main__":
    unittest.main()
