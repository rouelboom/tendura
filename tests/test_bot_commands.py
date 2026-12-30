from __future__ import annotations

import base64
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, ReplyKeyboardMarkup, Update, User
from telegram.ext import CommandHandler, MessageHandler

from tendura.config import Settings
from tendura.telegram.accounts import ACCOUNT_COMMANDS, _account_callback
from tendura.telegram.bot import (
    BOT_COMMANDS,
    CHECK_LABEL,
    CONNECT_LABEL,
    MENU_CONNECTION_LABELS,
    MENU_LAYOUT,
    RECONNECT_LABEL,
    _menu_button,
    _set_commands,
    _show_menu,
    _shutdown_callback,
    build_application,
)


def _settings() -> Settings:
    return Settings.from_environ(
        {
            "TENDURA_TELEGRAM_TOKEN": "123:token",
            "TENDURA_ADMIN_TELEGRAM_ID": "1",
            "TENDURA_TRAINING_ENDURANCE_SESSION": "session",
            "TENDURA_TRAINING_ENDURANCE_USER_ID": "athlete",
        }
    )


def _oauth_settings(state_db: Path) -> Settings:
    return Settings.from_environ(
        {
            "TENDURA_TELEGRAM_TOKEN": "123:token",
            "TENDURA_ADMIN_TELEGRAM_ID": "1",
            "TENDURA_STATE_DB": str(state_db),
            "TENDURA_COROS_OAUTH_FILE": str(state_db.parent / "coros.json"),
            "TENDURA_TE_OAUTH_CLIENT_ID": "registered-client",
            "TENDURA_TE_OAUTH_REDIRECT_URI": "https://bot.example/te/callback",
            "TENDURA_TE_OAUTH_CALLBACK_PORT": "8080",
            "TENDURA_TE_OAUTH_KEY": base64.b64encode(b"k" * 32).decode("ascii"),
            "TENDURA_TE_OAUTH_KEY_VERSION": "1",
        }
    )


def _message_update(text: str) -> Update:
    message = Message(
        1,
        datetime.now(timezone.utc),
        Chat(1, "private"),
        from_user=User(1, "Pavel", False),
        text=text,
    )
    return Update(1, message=message)


class BotCommandsTest(unittest.TestCase):
    def test_menu_lists_only_primary_commands(self) -> None:
        self.assertEqual(
            [
                "today",
                "tomorrow",
                "week",
                "feedback",
                "comment_coros",
                "comment",
                "confirm",
                "cancel",
                "edit",
            ],
            [item.command for item in BOT_COMMANDS],
        )

    def test_short_aliases_are_still_handled(self) -> None:
        settings = Settings.from_environ(
            {
                "TENDURA_TELEGRAM_TOKEN": "123:token",
                "TENDURA_ADMIN_TELEGRAM_ID": "1",
                "TENDURA_TRAINING_ENDURANCE_SESSION": "session",
                "TENDURA_TRAINING_ENDURANCE_USER_ID": "athlete",
            }
        )

        application = build_application(settings)
        handled = {
            command
            for handler in application.handlers[0]
            if isinstance(handler, CommandHandler)
            for command in handler.commands
        }

        self.assertLessEqual({"t", "tm", "w", "f", "cc", "c", "ok", "x", "e"}, handled)

    def test_menu_buttons_are_handled_before_free_text(self) -> None:
        application = build_application(_settings())
        handlers = application.handlers[0]
        commands = {
            command
            for handler in handlers
            if isinstance(handler, CommandHandler)
            for command in handler.commands
        }
        menu_index = next(
            index
            for index, handler in enumerate(handlers)
            if handler.callback is _menu_button
        )
        text_index = max(
            index
            for index, handler in enumerate(handlers)
            if isinstance(handler, MessageHandler)
        )

        self.assertLessEqual({"start", "menu"}, commands)
        self.assertLess(menu_index, text_index)
        for label in (label for row in MENU_LAYOUT for label in row):
            self.assertTrue(handlers[menu_index].check_update(_message_update(label)), label)
        for label in MENU_CONNECTION_LABELS:
            self.assertTrue(handlers[menu_index].check_update(_message_update(label)), label)

    def test_polling_opens_fresh_connection_through_proxy(self) -> None:
        settings = Settings.from_environ(
            {
                "TENDURA_TELEGRAM_TOKEN": "123:token",
                "TENDURA_TELEGRAM_PROXY": "http://127.0.0.1:8080",
                "TENDURA_ADMIN_TELEGRAM_ID": "1",
                "TENDURA_TRAINING_ENDURANCE_SESSION": "session",
                "TENDURA_TRAINING_ENDURANCE_USER_ID": "athlete",
            }
        )

        application = build_application(settings)
        polling_request, message_request = application.bot._request

        self.assertEqual(settings.telegram_proxy, polling_request._client_kwargs["proxy"])
        self.assertEqual(settings.telegram_proxy, message_request._client_kwargs["proxy"])
        limits = polling_request._client_kwargs["limits"]
        self.assertEqual(1, limits.max_connections)
        self.assertEqual(0, limits.max_keepalive_connections)

    def test_old_mode_does_not_create_accounts_state_or_handlers(self) -> None:
        application = build_application(_settings())
        self.assertNotIn("profile_store", application.bot_data)
        self.assertNotIn("te_oauth", application.bot_data)
        self.assertNotIn("te_callback", application.bot_data)
        handlers = application.handlers[0]
        commands = {
            command
            for handler in handlers
            if isinstance(handler, CommandHandler)
            for command in handler.commands
        }
        self.assertNotIn("invite", commands)
        self.assertNotIn("invite_shared", commands)
        self.assertNotIn("invite_permanent", commands)
        self.assertNotIn("profile", commands)
        self.assertFalse(
            any(
                getattr(handler, "callback", None) is _account_callback
                for handler in handlers
            )
        )

    def test_oauth_mode_registers_handlers_before_legacy_start_and_text(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        application = build_application(
            _oauth_settings(Path(directory.name) / "state.sqlite3")
        )
        self.assertIsNotNone(application.bot_data["profile_store"])
        self.assertIsNotNone(application.bot_data["te_oauth"])
        self.assertEqual(8080, application.bot_data["te_callback"].port)
        handlers = application.handlers[0]
        commands = {
            command
            for handler in handlers
            if isinstance(handler, CommandHandler)
            for command in handler.commands
        }
        expected = {
            "start",
            "profile",
            "connect",
            "check",
            "time",
            "timezone",
            "notifications_on",
            "notifications_off",
            "disconnect",
            "delete",
            "invite",
            "invite_shared",
            "invite_permanent",
            "revoke",
            "status",
            "block",
            "unblock",
        }
        self.assertLessEqual(expected, commands)
        account_start = next(
            index
            for index, handler in enumerate(handlers)
            if isinstance(handler, CommandHandler)
            and "start" in handler.commands
            and handler.callback is not _show_menu
        )
        legacy_start = next(
            index
            for index, handler in enumerate(handlers)
            if isinstance(handler, CommandHandler)
            and handler.callback is _show_menu
        )
        account_callback = next(
            index
            for index, handler in enumerate(handlers)
            if getattr(handler, "callback", None) is _account_callback
        )
        text_index = max(
            index
            for index, handler in enumerate(handlers)
            if isinstance(handler, MessageHandler)
        )
        self.assertLess(account_start, legacy_start)
        self.assertLess(account_start, text_index)
        self.assertLess(account_callback, text_index)


class MenuTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.message = SimpleNamespace(text=None, reply_text=AsyncMock())
        self.update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1), effective_message=self.message
        )
        self.context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={"settings": SimpleNamespace(allowed_telegram_id=1)}
            ),
            user_data={},
            args=None,
        )

    async def test_start_shows_persistent_menu(self) -> None:
        await _show_menu(self.update, self.context)

        markup = self.message.reply_text.await_args.kwargs["reply_markup"]
        self.assertIsInstance(markup, ReplyKeyboardMarkup)
        self.assertTrue(markup.is_persistent)
        self.assertEqual(
            [list(row) for row in MENU_LAYOUT],
            [[button.text for button in row] for row in markup.keyboard],
        )

    async def test_menu_buttons_run_commands(self) -> None:
        expected = {
            "Сегодня": "_today",
            "Завтра": "_tomorrow",
            "Неделя": "_week",
            "Самочувствие и нагрузка": "_prepare_feedback",
            "Отчёт из COROS": "_comment_coros",
            "Написать отчёт": "_prepare_comment",
        }
        self.assertEqual(set(expected), {label for row in MENU_LAYOUT for label in row})
        for label, name in expected.items():
            with patch(f"tendura.telegram.bot.{name}", new_callable=AsyncMock) as handler:
                self.message.text = label
                await _menu_button(self.update, self.context)
                handler.assert_awaited_once_with(self.update, self.context)
        for label in (CONNECT_LABEL, RECONNECT_LABEL):
            with patch("tendura.telegram.bot.connect_command", new_callable=AsyncMock) as handler:
                self.message.text = label
                await _menu_button(self.update, self.context)
                handler.assert_awaited_once_with(self.update, self.context)
        with patch("tendura.telegram.bot.check_command", new_callable=AsyncMock) as handler:
            self.message.text = CHECK_LABEL
            await _menu_button(self.update, self.context)
            handler.assert_awaited_once_with(self.update, self.context)


class CallbackLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def test_starts_and_closes_coros_and_te_callback_servers(self) -> None:
        coros = SimpleNamespace(start=AsyncMock(), close=AsyncMock())
        te = SimpleNamespace(start=AsyncMock(), close=AsyncMock())
        set_commands = AsyncMock()
        application = SimpleNamespace(
            bot_data={
                "settings": SimpleNamespace(te_oauth=object()),
                "coros_callback": coros,
                "te_callback": te,
            },
            bot=SimpleNamespace(
                set_my_commands=set_commands, username="tendura_bot"
            ),
        )
        await _set_commands(application)
        coros.start.assert_awaited_once()
        te.start.assert_awaited_once()
        self.assertEqual("tg://resolve?domain=tendura_bot", coros.return_url)
        self.assertEqual("tg://resolve?domain=tendura_bot", te.return_url)
        commands = set_commands.await_args.args[0]
        self.assertEqual(
            [item.command for item in BOT_COMMANDS],
            [item.command for item in commands[: len(BOT_COMMANDS)]],
        )
        self.assertEqual(
            [item.command for item in ACCOUNT_COMMANDS],
            [item.command for item in commands[len(BOT_COMMANDS) :]],
        )
        await _shutdown_callback(application)
        coros.close.assert_awaited_once()
        te.close.assert_awaited_once()

    async def test_old_mode_sets_only_legacy_commands(self) -> None:
        coros = SimpleNamespace(start=AsyncMock(), close=AsyncMock())
        set_commands = AsyncMock()
        application = SimpleNamespace(
            bot_data={
                "settings": SimpleNamespace(te_oauth=None),
                "coros_callback": coros,
            },
            bot=SimpleNamespace(
                set_my_commands=set_commands, username="tendura_bot"
            ),
        )
        await _set_commands(application)
        coros.start.assert_awaited_once()
        self.assertEqual("tg://resolve?domain=tendura_bot", coros.return_url)
        commands = set_commands.await_args.args[0]
        self.assertEqual(
            [item.command for item in BOT_COMMANDS],
            [item.command for item in commands],
        )

    async def test_resolves_bot_username_for_callback_return_url(self) -> None:
        coros = SimpleNamespace(start=AsyncMock(), close=AsyncMock())
        application = SimpleNamespace(
            bot_data={
                "settings": SimpleNamespace(te_oauth=None),
                "coros_callback": coros,
            },
            bot=SimpleNamespace(
                set_my_commands=AsyncMock(),
                get_me=AsyncMock(
                    return_value=SimpleNamespace(username="tendura_bot")
                ),
            ),
        )
        await _set_commands(application)
        self.assertEqual("tg://resolve?domain=tendura_bot", coros.return_url)
