from __future__ import annotations

import base64
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx

from tendura.config import Settings
from tendura.core.notification_state import NotificationState
from tendura.core.profiles import ProfileStore, SCHEMA_VERSION
from tendura.telegram import accounts
from tendura.telegram.accounts import start_command
from tendura.telegram.bot import MENU_LAYOUT, _show_menu, build_application
from tendura.telegram.notifications import DAILY_KIND
from tendura.training_endurance.client import GRAPHQL_URL
from tendura.training_endurance.oauth import (
    DISCOVERY_URL,
    PROVIDER,
    SCOPES,
    TrainingEnduranceOAuth,
    TrainingEnduranceOAuthNotConnectedError,
)

AUTHORIZE_URL = "https://oauth.trainingendurance.com/authorize"
TOKEN_URL = "https://oauth.trainingendurance.com/token"
REDIRECT_URI = "https://bot.example/te/callback"
CLIENT_ID = "registered-client-1"
KEY = b"0123456789abcdef0123456789abcdef"
SCOPE_VALUE = " ".join(SCOPES)
OWNER_TELEGRAM_ID = 42


def _buttons(markup) -> dict[str, str]:
    return {
        button.text: button.callback_data
        for row in markup.inline_keyboard
        for button in row
    }


class OwnerMigrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.sqlite3"

    def _settings(self, **overrides: str) -> Settings:
        values = {
            "TENDURA_TELEGRAM_TOKEN": "123:token",
            "TENDURA_ALLOWED_TELEGRAM_ID": str(OWNER_TELEGRAM_ID),
            "TENDURA_STATE_DB": str(self.path),
            "TENDURA_COROS_OAUTH_FILE": str(
                Path(self.tmp.name) / "coros-oauth.json"
            ),
            "TENDURA_TE_OAUTH_CLIENT_ID": CLIENT_ID,
            "TENDURA_TE_OAUTH_REDIRECT_URI": REDIRECT_URI,
            "TENDURA_TE_OAUTH_CALLBACK_PORT": "8080",
            "TENDURA_TE_OAUTH_KEY": base64.b64encode(KEY).decode("ascii"),
            "TENDURA_TE_OAUTH_KEY_VERSION": "1",
        }
        values.update(overrides)
        return Settings.from_environ(values)

    def _message_update(self, user_id: int):
        message = SimpleNamespace(text=None, reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_chat=SimpleNamespace(id=user_id, type="private"),
            effective_message=message,
            callback_query=None,
        )
        return update, message

    def _oauth(self, me_id: str):
        calls = {"discovery": 0, "token": 0, "user_info": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if request.method == "GET" and url == DISCOVERY_URL:
                calls["discovery"] += 1
                return httpx.Response(
                    200,
                    json={
                        "authorization_endpoint": AUTHORIZE_URL,
                        "token_endpoint": TOKEN_URL,
                    },
                    request=request,
                )
            if request.method == "POST" and url == TOKEN_URL:
                calls["token"] += 1
                return httpx.Response(
                    200,
                    json={
                        "access_token": f"access-{me_id}",
                        "refresh_token": f"refresh-{me_id}",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "scope": SCOPE_VALUE,
                    },
                    request=request,
                )
            if request.method == "POST" and url == GRAPHQL_URL:
                calls["user_info"] += 1
                return httpx.Response(
                    200,
                    json={"data": {"userInfo": {"id": me_id}}},
                    request=request,
                )
            self.fail(f"unexpected request {request.method} {url}")

        http = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False
        )
        self.addAsyncCleanup(http.aclose)
        return http, calls

    async def _start_oauth(
        self, oauth: TrainingEnduranceOAuth, profile_id: int, chat_id: int
    ) -> str:
        url = await oauth.start(profile_id, chat_id)
        return parse_qs(urlsplit(url).query)["state"][0]

    async def test_owner_profile_created_once_with_settings_and_coros(self) -> None:
        settings = self._settings(
            TENDURA_TIMEZONE="Asia/Yekaterinburg",
            TENDURA_NOTIFICATION_TIME="08:45",
            TENDURA_COROS_REDIRECT_URI="https://bot.example/coros/callback",
            TENDURA_COROS_CALLBACK_PORT="8081",
        )
        application = build_application(settings)
        store: ProfileStore = application.bot_data["profile_store"]
        owner = store.get_profile_by_telegram_id(OWNER_TELEGRAM_ID)
        self.assertIsNotNone(owner)
        self.assertEqual("active", owner.status)
        self.assertEqual("Asia/Yekaterinburg", owner.timezone)
        self.assertEqual(dt_time(8, 45), owner.notification_time)
        self.assertTrue(owner.notifications_enabled)
        self.assertEqual(1, len(store.list_profiles()))
        self.assertEqual([], store.list_invitations())
        self.assertIn("coros_client", application.bot_data)
        self.assertIn("coros_oauth", application.bot_data)
        self.assertIn("coros_callback", application.bot_data)

        updated = store.update_profile_settings(
            owner.id,
            timezone="UTC",
            notification_time=dt_time(6, 30),
            notifications_enabled=False,
        )
        connection = store.save_connection(
            owner.id,
            PROVIDER,
            "te-owner",
            access_token="synthetic-access-owner",
            refresh_token="synthetic-refresh-owner",
            expires_at=2000.0,
            scopes=SCOPES,
        )
        day = date(2026, 12, 29)
        state = NotificationState(self.path)
        state.mark_delivered(owner.id, DAILY_KIND, day)

        restarted = build_application(settings)
        restarted_store: ProfileStore = restarted.bot_data["profile_store"]
        self.assertEqual(updated, restarted_store.get_profile(owner.id))
        self.assertEqual(
            updated,
            restarted_store.get_profile_by_telegram_id(OWNER_TELEGRAM_ID),
        )
        self.assertEqual(1, len(restarted_store.list_profiles()))
        self.assertEqual(
            connection,
            restarted_store.load_connection(owner.id, PROVIDER),
        )
        self.assertTrue(
            state.was_delivered(owner.id, DAILY_KIND, day)
        )

    async def test_first_transition_moves_only_current_legacy_day_mark(self) -> None:
        settings = self._settings(TENDURA_TIMEZONE="Europe/Moscow")
        today = datetime.now(settings.timezone).date()
        state = NotificationState(self.path)
        state.mark_sent(today - timedelta(days=1))
        application = build_application(settings)
        store: ProfileStore = application.bot_data["profile_store"]
        owner = store.get_profile_by_telegram_id(OWNER_TELEGRAM_ID)
        self.assertFalse(
            state.was_delivered(owner.id, DAILY_KIND, today)
        )
        self.assertFalse(
            state.was_delivered(
                owner.id, DAILY_KIND, today - timedelta(days=1)
            )
        )

        other_path = Path(self.tmp.name) / "today.sqlite3"
        other_settings = self._settings(
            TENDURA_STATE_DB=str(other_path),
            TENDURA_TIMEZONE="Europe/Moscow",
        )
        today_state = NotificationState(other_path)
        today_state.mark_sent(today)
        other_app = build_application(other_settings)
        other_store: ProfileStore = other_app.bot_data["profile_store"]
        other_owner = other_store.get_profile_by_telegram_id(OWNER_TELEGRAM_ID)
        self.assertTrue(
            today_state.was_delivered(other_owner.id, DAILY_KIND, today)
        )
        self.assertFalse(
            today_state.was_delivered(
                other_owner.id, DAILY_KIND, today - timedelta(days=1)
            )
        )

    async def test_existing_owner_profile_is_preserved_and_gets_legacy_mark(
        self,
    ) -> None:
        settings = self._settings(
            TENDURA_TIMEZONE="Asia/Yekaterinburg",
            TENDURA_NOTIFICATION_TIME="08:45",
        )
        store = ProfileStore(self.path, key=KEY, key_version=1)
        profile = store.create_profile(
            OWNER_TELEGRAM_ID,
            "active",
            "UTC",
            dt_time(5, 0),
            False,
        )
        today = datetime.now(settings.timezone).date()
        state = NotificationState(self.path)
        state.mark_sent(today)

        application = build_application(settings)
        migrated_store: ProfileStore = application.bot_data["profile_store"]
        self.assertEqual(profile, migrated_store.get_profile(profile.id))
        self.assertEqual(1, len(migrated_store.list_profiles()))
        self.assertTrue(state.was_delivered(profile.id, DAILY_KIND, today))

    async def test_upgrades_schema_three_and_adds_owner_marker(self) -> None:
        store = ProfileStore(self.path, key=KEY, key_version=1)
        profile = store.create_profile(
            1001, "active", "Europe/Moscow", dt_time(7, 0), True
        )
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("DROP TABLE owner_profile_migrations")
            connection.execute(
                "UPDATE schema_version SET version = 3 WHERE id = 1"
            )
            connection.commit()

        upgraded = ProfileStore(self.path, key=KEY, key_version=1)
        self.assertEqual(profile, upgraded.get_profile(profile.id))
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(
                [(1, SCHEMA_VERSION)],
                connection.execute(
                    "SELECT id, version FROM schema_version"
                ).fetchall(),
            )
            self.assertEqual(
                [
                    ("owner_profile_migrations",)
                ],
                connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'owner_profile_migrations'"
                ).fetchall(),
            )

    async def test_deleted_owner_profile_is_not_restored_before_or_after_purge(
        self,
    ) -> None:
        settings = self._settings()
        application = build_application(settings)
        store: ProfileStore = application.bot_data["profile_store"]
        owner = store.get_profile_by_telegram_id(OWNER_TELEGRAM_ID)
        self.assertTrue(
            store.delete_profile_data(owner.id, deleted_at=time.time())
        )

        restarted = build_application(settings)
        restarted_store: ProfileStore = restarted.bot_data["profile_store"]
        kept = restarted_store.get_profile_by_telegram_id(OWNER_TELEGRAM_ID)
        self.assertIsNotNone(kept)
        self.assertEqual("deleted", kept.status)
        self.assertEqual(1, len(restarted_store.list_profiles()))

        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute(
                "UPDATE profiles SET deleted_at = ? WHERE id = ?",
                (time.time() - 31 * 86400, owner.id),
            )
            connection.commit()

        purged = build_application(settings)
        purged_store: ProfileStore = purged.bot_data["profile_store"]
        self.assertIsNone(
            purged_store.get_profile_by_telegram_id(OWNER_TELEGRAM_ID)
        )
        self.assertEqual([], purged_store.list_profiles())

        again = build_application(settings)
        again_store: ProfileStore = again.bot_data["profile_store"]
        self.assertIsNone(
            again_store.get_profile_by_telegram_id(OWNER_TELEGRAM_ID)
        )
        self.assertEqual([], again_store.list_profiles())

    async def test_owner_start_leads_to_connect_until_connected(self) -> None:
        settings = self._settings()
        application = build_application(settings)
        store: ProfileStore = application.bot_data["profile_store"]
        owner = store.get_profile_by_telegram_id(OWNER_TELEGRAM_ID)
        context = SimpleNamespace(
            application=application,
            user_data={},
            args=[],
            bot=SimpleNamespace(
                username="tendura_bot",
                get_me=AsyncMock(
                    return_value=SimpleNamespace(username="tendura_bot")
                ),
            ),
        )
        update, message = self._message_update(OWNER_TELEGRAM_ID)
        await start_command(update, context, menu_handler=_show_menu)
        text = message.reply_text.await_args.args[0]
        markup = message.reply_text.await_args.kwargs.get("reply_markup")
        self.assertEqual(accounts.PRE_CONNECT_GREETING, text)
        self.assertEqual(
            [[accounts.CONNECT_LABEL]],
            [[button.text for button in row] for row in markup.keyboard],
        )

        store.save_connection(
            owner.id,
            PROVIDER,
            "te-owner",
            access_token="synthetic-access-owner",
            refresh_token="synthetic-refresh-owner",
            expires_at=time.time() + 3600,
            scopes=SCOPES,
        )
        update, message = self._message_update(OWNER_TELEGRAM_ID)
        await start_command(update, context, menu_handler=_show_menu)
        self.assertIn(
            "Выберите действие",
            message.reply_text.await_args.args[0],
        )
        markup = message.reply_text.await_args.kwargs.get("reply_markup")
        self.assertEqual(
            [list(row) for row in MENU_LAYOUT]
            + [["Подключить TE повторно", "Проверить подключение с TE"]],
            [[button.text for button in row] for row in markup.keyboard],
        )

    async def test_owner_legacy_external_id_match_requires_confirmation(self) -> None:
        settings = self._settings(
            TENDURA_TRAINING_ENDURANCE_USER_ID="te-owner-legacy"
        )
        application = build_application(settings)
        store: ProfileStore = application.bot_data["profile_store"]
        owner = store.get_profile_by_telegram_id(OWNER_TELEGRAM_ID)
        oauth: TrainingEnduranceOAuth = application.bot_data["te_oauth"]
        http, calls = self._oauth("te-owner-legacy")
        oauth._http = http

        state = await self._start_oauth(
            oauth, owner.id, owner.telegram_id
        )
        self.assertTrue(await oauth.callback(state, "auth-code"))
        self.assertIsNone(store.load_connection(owner.id, PROVIDER))
        self.assertEqual(
            "awaiting_confirmation", (await oauth.status(owner.id)).state
        )
        token = await oauth.pending_confirmation(owner.id, owner.telegram_id)
        self.assertIsNotNone(token)
        self.assertTrue(
            await oauth.confirm(owner.id, owner.telegram_id, token)
        )
        connection = store.load_connection(owner.id, PROVIDER)
        self.assertEqual("te-owner-legacy", connection.external_id)
        self.assertEqual(1, calls["token"])

        next_http, _ = self._oauth("te-other")
        oauth._http = next_http
        state = await self._start_oauth(
            oauth, owner.id, owner.telegram_id
        )
        self.assertFalse(await oauth.callback(state, "auth-code"))
        status = await oauth.status(owner.id)
        self.assertEqual("failed", status.state)
        self.assertIn("не совпадает", status.error)
        self.assertIn("Подключение не изменено", status.error)
        self.assertIn(
            "не совпадает", accounts._oauth_status_message(status)
        )
        self.assertEqual(
            connection, store.load_connection(owner.id, PROVIDER)
        )
        self.assertFalse(
            await oauth.pending_confirmation(owner.id, owner.telegram_id)
        )

    async def test_participant_cannot_use_owner_legacy_external_id(self) -> None:
        settings = self._settings(
            TENDURA_TRAINING_ENDURANCE_USER_ID="te-owner-legacy"
        )
        application = build_application(settings)
        store: ProfileStore = application.bot_data["profile_store"]
        participant = store.create_profile(
            1001, "active", "Europe/Moscow", dt_time(7, 0), True
        )
        oauth: TrainingEnduranceOAuth = application.bot_data["te_oauth"]
        http, calls = self._oauth("te-owner-legacy")
        oauth._http = http

        state = await self._start_oauth(
            oauth, participant.id, participant.telegram_id
        )
        self.assertFalse(await oauth.callback(state, "auth-code"))
        status = await oauth.status(participant.id)
        self.assertEqual("failed", status.state)
        self.assertIn("владельца", status.error)
        self.assertIn("другому профилю", status.error)
        self.assertIsNone(
            store.load_connection(participant.id, PROVIDER)
        )
        self.assertIsNone(
            store.load_connection(
                store.get_profile_by_telegram_id(OWNER_TELEGRAM_ID).id,
                PROVIDER,
            )
        )
        self.assertEqual(1, calls["user_info"])

        with self.assertRaises(TrainingEnduranceOAuthNotConnectedError):
            await oauth.access(participant.id)
        self.assertEqual(1, calls["token"])

        other_http, other_calls = self._oauth("te-participant")
        oauth._http = other_http
        state = await self._start_oauth(
            oauth, participant.id, participant.telegram_id
        )
        self.assertTrue(await oauth.callback(state, "auth-code"))
        token = await oauth.pending_confirmation(
            participant.id, participant.telegram_id
        )
        self.assertTrue(
            await oauth.confirm(participant.id, participant.telegram_id, token)
        )
        connection = store.load_connection(participant.id, PROVIDER)
        self.assertEqual("te-participant", connection.external_id)
        self.assertEqual(1, other_calls["token"])


if __name__ == "__main__":
    unittest.main()
