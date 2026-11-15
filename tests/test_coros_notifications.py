import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tendura.coros.client import CorosAuthorizationError, CorosTemporaryError
from tendura.telegram.bot import _comment_coros
from tendura.telegram.notifications import _check_coros_authorization


class CorosNotificationsTest(unittest.IsolatedAsyncioTestCase):
    async def test_command_explains_error_without_exception_details(self):
        from datetime import timezone
        message = SimpleNamespace(reply_text=AsyncMock())
        settings = SimpleNamespace(allowed_telegram_id=42, timezone=timezone.utc)
        client = SimpleNamespace(latest_activity=AsyncMock(side_effect=CorosAuthorizationError('secret')))
        context = SimpleNamespace(application=SimpleNamespace(bot_data={'settings': settings, 'coros_client': client}), user_data={})
        update = SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_message=message)
        await _comment_coros(update, context)
        response = message.reply_text.await_args.args[0]
        self.assertIn('повторный вход', response)
        self.assertNotIn('secret', response)

    async def test_delivery_retry_restart_deduplication_and_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = SimpleNamespace(state_db=Path(directory) / 'state.db', allowed_telegram_id=42)
            client = SimpleNamespace(check_authorization=AsyncMock(side_effect=CorosAuthorizationError('secret')))
            bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError('offline')))
            def context():
                return SimpleNamespace(application=SimpleNamespace(bot_data={'settings': settings, 'coros_client': client}), bot=bot)
            with patch('tendura.telegram.notifications.time.time', return_value=100):
                with self.assertRaises(RuntimeError):
                    await _check_coros_authorization(context())
                bot.send_message.side_effect = None
                await _check_coros_authorization(context())
                await _check_coros_authorization(context())
                self.assertEqual(2, bot.send_message.await_count)
                self.assertEqual(42, bot.send_message.await_args.kwargs['chat_id'])
                self.assertNotIn('secret', bot.send_message.await_args.kwargs['text'])
                client.check_authorization.side_effect = None
                await _check_coros_authorization(context())
                await _check_coros_authorization(context())
                self.assertEqual(3, bot.send_message.await_count)

    async def test_temporary_error_waits_and_repeats_at_bounded_rate(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = SimpleNamespace(state_db=Path(directory) / 'state.db', allowed_telegram_id=42)
            client = SimpleNamespace(check_authorization=AsyncMock(side_effect=CorosTemporaryError('offline')))
            bot = SimpleNamespace(send_message=AsyncMock())
            context = SimpleNamespace(application=SimpleNamespace(bot_data={'settings': settings, 'coros_client': client}), bot=bot)
            for now in (0, 86399, 86400, 86401, 86400 + 7 * 86400):
                with patch('tendura.telegram.notifications.time.time', return_value=now):
                    await _check_coros_authorization(context)
            self.assertEqual(2, bot.send_message.await_count)
