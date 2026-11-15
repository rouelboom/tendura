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


def _notification_process(db, ready, start, sent):
    import asyncio
    from tendura.telegram.notifications import _check_coros_authorization

    class Bot:
        async def send_message(self, **kwargs):
            sent.put(kwargs['text'])
            await asyncio.sleep(0.3)

    async def run():
        settings = SimpleNamespace(state_db=Path(db), allowed_telegram_id=42)
        client = SimpleNamespace(check_authorization=AsyncMock(side_effect=CorosAuthorizationError('secret')))
        context = SimpleNamespace(application=SimpleNamespace(bot_data={'settings': settings, 'coros_client': client}), bot=Bot())
        ready.put(True)
        await asyncio.to_thread(start.wait)
        await _check_coros_authorization(context)

    asyncio.run(run())


class CorosProcessTest(unittest.TestCase):
    def test_two_processes_send_only_once(self):
        import multiprocessing
        import queue
        with tempfile.TemporaryDirectory() as directory:
            ctx = multiprocessing.get_context('spawn')
            ready, sent, start = ctx.Queue(), ctx.Queue(), ctx.Event()
            processes = [ctx.Process(target=_notification_process, args=(str(Path(directory) / 'state.db'), ready, start, sent)) for _ in range(2)]
            for process in processes:
                process.start()
            try:
                for _ in processes:
                    ready.get(timeout=10)
                start.set()
                for process in processes:
                    process.join(10)
                    self.assertEqual(0, process.exitcode)
                self.assertIn('COROS', sent.get(timeout=2))
                with self.assertRaises(queue.Empty):
                    sent.get(timeout=0.5)
            finally:
                for process in processes:
                    if process.is_alive():
                        process.terminate()
                        process.join()


class CorosMcpStateTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_mcp_failure_persists_until_actual_success(self):
        import json
        from datetime import date
        import httpx
        from tendura.coros.client import CorosClient
        from tendura.core.notification_state import NotificationState

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            tokens = path / 'tokens.json'
            tokens.write_text(json.dumps({'client_id': 'id', 'access_token': 'a', 'refresh_token': 'r', 'expires_at': 9999999999, 'lifetime': 2592000, 'migration_done': True, 'generation': 'generation'}))
            tokens.chmod(0o600)
            state = NotificationState(path / 'state.db')
            http = SimpleNamespace(post=AsyncMock(side_effect=httpx.ConnectError('secret')))
            client = CorosClient(tokens, client=http, state=state)
            settings = SimpleNamespace(state_db=path / 'state.db', allowed_telegram_id=42)
            bot = SimpleNamespace(send_message=AsyncMock())
            def context(client):
                return SimpleNamespace(application=SimpleNamespace(bot_data={'settings': settings, 'coros_client': client}), bot=bot)
            with patch('tendura.coros.client.time.time', return_value=100):
                with self.assertRaises(CorosTemporaryError):
                    await client.latest_activity(today=date(2026, 1, 1))
            client = CorosClient(tokens, client=http, state=NotificationState(path / 'state.db'))
            with patch('tendura.telegram.notifications.time.time', return_value=86500):
                await _check_coros_authorization(context(client))
                await _check_coros_authorization(context(client))
            self.assertEqual(1, bot.send_message.await_count)
            http.post.side_effect = None
            http.post.return_value = httpx.Response(200, json={'result': {'content': [{'text': '[]'}]}}, request=httpx.Request('POST', 'https://example.org'))
            with patch('tendura.coros.client.time.time', return_value=86501):
                await client.latest_activity(today=date(2026, 1, 1))
            with patch('tendura.telegram.notifications.time.time', return_value=86502):
                await _check_coros_authorization(context(client))
                await _check_coros_authorization(context(client))
            self.assertEqual(2, bot.send_message.await_count)
            self.assertIn('снова', bot.send_message.await_args.kwargs['text'])


class CorosCancellationTest(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_send_releases_lock_and_retries(self):
        import asyncio
        with tempfile.TemporaryDirectory() as directory:
            settings = SimpleNamespace(state_db=Path(directory) / 'state.db', allowed_telegram_id=42)
            client = SimpleNamespace(check_authorization=AsyncMock(side_effect=CorosAuthorizationError('secret')))
            entered = asyncio.Event()
            async def blocked(**kwargs):
                entered.set()
                await asyncio.Event().wait()
            bot = SimpleNamespace(send_message=AsyncMock(side_effect=blocked))
            def context():
                return SimpleNamespace(application=SimpleNamespace(bot_data={'settings': settings, 'coros_client': client}), bot=bot)
            task = asyncio.create_task(_check_coros_authorization(context()))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            bot.send_message.side_effect = None
            await asyncio.wait_for(_check_coros_authorization(context()), timeout=2)
            await _check_coros_authorization(context())
            self.assertEqual(2, bot.send_message.await_count)

    async def test_new_outage_gets_its_own_start_time(self):
        from tendura.core.notification_state import NotificationState
        with tempfile.TemporaryDirectory() as directory:
            state = NotificationState(Path(directory) / 'state.db')
            state.record_mcp('temporary', 0)
            self.assertTrue(state.coros_transition('temporary', 86400, 0))
            state.mark_coros_sent('temporary', 86400)
            state.record_mcp('healthy', 86500)
            state.record_mcp('temporary', 86600)
            self.assertFalse(state.coros_transition('temporary', 86601, state.mcp_state()[1]))
