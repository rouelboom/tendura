from __future__ import annotations

import asyncio
import fcntl
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from tendura.coros.client import (
    COROS_LOCK_TIMEOUT, COROS_REFRESH_ATTEMPTS, COROS_REFRESH_TIMEOUT,
    CorosAuthorizationError, CorosClient, CorosTemporaryError,
)
from tendura.coros.oauth import CALLBACK_CLOSE_TIMEOUT
from tendura.core.notification_state import NotificationState
from tendura.telegram.notifications import COROS_DELIVERY_TIMEOUT, _check_coros_authorization


class CorosReliabilityTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'tokens.json'
        self.tokens = {'client_id': 'id', 'access_token': 'old', 'refresh_token': 'r',
                       'generation': 'g1', 'expires_at': 100, 'lifetime': 100,
                       'migration_done': True}
        self.save_tokens(self.tokens)
        settings = SimpleNamespace(state_db=Path(self.tmp.name) / 'state.db', allowed_telegram_id=42)
        self.state = NotificationState(settings.state_db)
        self.http = SimpleNamespace(post=AsyncMock())
        self.client = CorosClient(self.path, client=self.http, state=self.state)
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.context = SimpleNamespace(application=SimpleNamespace(
            bot_data={'settings': settings, 'coros_client': self.client}), bot=self.bot)

    def save_tokens(self, tokens):
        self.path.write_text(json.dumps(tokens))
        self.path.chmod(0o600)

    def response(self, body):
        return httpx.Response(200, json=body, request=httpx.Request('POST', 'https://example.org'))

    def rotation(self):
        return self.response({'access_token': 'new', 'refresh_token': 'rotated', 'expires_in': 1000000})

    def use_clock(self):
        loop = asyncio.get_running_loop()
        self.clock = loop.time()
        clock_patch = patch.object(loop, 'time', side_effect=lambda: self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        # Виртуальный скачок часов не означает долгого выполнения callback.
        original_duration = loop.slow_callback_duration
        loop.slow_callback_duration = 1000
        self.addCleanup(setattr, loop, 'slow_callback_duration', original_duration)

    async def advance(self, seconds):
        self.clock += seconds
        for _ in range(5):
            await asyncio.sleep(0)

    def stop_budget(self):
        unit = (Path(__file__).resolve().parents[1] / 'deploy/tendura.service').read_text()
        budget = int(next(line.split('=', 1)[1] for line in unit.splitlines()
                          if line.startswith('TimeoutStopSec=')))
        maximum = (2 * COROS_DELIVERY_TIMEOUT + 2 * COROS_LOCK_TIMEOUT
                   + COROS_REFRESH_ATTEMPTS * COROS_REFRESH_TIMEOUT
                   + sum(0.2 * (attempt + 1) for attempt in range(COROS_REFRESH_ATTEMPTS - 1))
                   + CALLBACK_CLOSE_TIMEOUT)
        self.assertGreater(budget, maximum)
        return budget

    async def test_job_queue_shutdown_keeps_delayed_rotation_within_unit_budget(self):
        from telegram.ext import Application

        for delays in ((18,), (89, 89, 89)):
            with self.subTest(delays=delays):
                self.save_tokens(self.tokens)
                db = Path(self.tmp.name) / f'shutdown-{len(delays)}.db'
                self.context.application.bot_data['settings'].state_db = db
                NotificationState(db).record_mcp('temporary', 0, 'g1')
                self.http.post.reset_mock()
                self.bot.send_message.reset_mock()
                application = Application.builder().token('123:dummy').build()
                entered, release = asyncio.Queue(), asyncio.Queue()
                send_entered, send_release = asyncio.Event(), asyncio.Event()
                async def post(*args, **kwargs):
                    await entered.put(True)
                    await release.get()
                    if self.http.post.await_count < len(delays):
                        raise httpx.ConnectTimeout('synthetic')
                    return self.rotation()
                async def send(**kwargs):
                    send_entered.set()
                    await send_release.wait()
                self.http.post.side_effect = post
                self.bot.send_message.side_effect = send
                async def job(_):
                    await _check_coros_authorization(self.context)
                await application.job_queue.start()
                try:
                    application.job_queue.run_once(job, 0)
                    await asyncio.wait_for(entered.get(), 2)
                    if not hasattr(self, 'clock'):
                        self.use_clock()
                    started = self.clock
                    stopped = asyncio.create_task(application.job_queue.stop(wait=True))
                    for attempt, delay in enumerate(delays):
                        await self.advance(delay)
                        self.assertFalse(stopped.done())
                        release.put_nowait(True)
                        await self.advance(0)
                        if attempt < len(delays) - 1:
                            await self.advance(0.2 * (attempt + 1))
                            await entered.get()
                    await send_entered.wait()
                    await self.advance(9)
                    self.assertFalse(stopped.done())
                    send_release.set()
                    for _ in range(10):
                        await self.advance(0.1)
                    self.assertTrue(stopped.done())
                    await stopped
                    self.assertLess(self.clock - started, self.stop_budget())
                    saved = json.loads(self.path.read_text())
                    self.assertEqual('rotated', saved['refresh_token'])
                    self.assertNotIn('refresh_pending', saved)
                    self.assertEqual(len(delays), self.http.post.await_count)
                    self.bot.send_message.assert_awaited_once()
                finally:
                    send_release.set()
                    if application.job_queue.scheduler.running:
                        await application.job_queue.stop()

    async def test_slow_refresh_gets_full_budget_after_delivery_lock_wait(self):
        self.use_clock()
        entered, release = asyncio.Event(), asyncio.Event()
        send_entered, send_release = asyncio.Event(), asyncio.Event()
        self.state.record_mcp('temporary', 0, 'g1')
        async def post(*args, **kwargs):
            entered.set()
            await release.wait()
            return self.rotation()
        async def send(**kwargs):
            send_entered.set()
            await send_release.wait()
        self.http.post.side_effect = post
        self.bot.send_message.side_effect = send
        db = self.context.application.bot_data['settings'].state_db
        fd = os.open(str(db) + '.coros-notifications.lock', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            task = asyncio.create_task(_check_coros_authorization(self.context))
            await self.advance(0)
            await self.advance(9)
            self.http.post.assert_not_awaited()
            fcntl.flock(fd, fcntl.LOCK_UN)
            await self.advance(0.1)
            self.assertTrue(entered.is_set())
            await self.advance(11)
            self.assertFalse(task.done())
            release.set()
            await send_entered.wait()
            await self.advance(9)
            self.assertFalse(task.done())
            send_release.set()
            await task
            saved = json.loads(self.path.read_text())
            self.assertEqual('rotated', saved['refresh_token'])
            self.assertNotIn('refresh_pending', saved)
            self.http.post.assert_awaited_once()
            self.bot.send_message.assert_awaited_once()
            self.assertEqual(('temporary', 0), await self.client.mcp_state())
            await _check_coros_authorization(self.context)
            self.bot.send_message.assert_awaited_once()
        finally:
            os.close(fd)

    async def test_exchange_deadline_notifies_immediately_and_preserves_pending(self):
        self.use_clock()
        entered = asyncio.Event()
        async def post(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        self.http.post.side_effect = post
        with patch('tendura.coros.client.time.time', return_value=100):
            task = asyncio.create_task(_check_coros_authorization(self.context))
            await entered.wait()
            await self.advance(91)
            self.assertTrue(task.done())
            await task
            self.assertIn('refresh_pending', json.loads(self.path.read_text()))
            self.bot.send_message.assert_awaited_once()
            self.assertIn('требует внимания', self.bot.send_message.await_args.kwargs['text'])
            await _check_coros_authorization(self.context)
            self.http.post.assert_awaited_once()
            self.bot.send_message.assert_awaited_once()

    async def test_application_cancellation_preserves_pending_and_startup_notifies(self):
        entered = asyncio.Event()
        async def post(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        self.http.post.side_effect = post
        task = asyncio.create_task(_check_coros_authorization(self.context))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.bot.send_message.assert_not_awaited()
        self.assertIn('refresh_pending', json.loads(self.path.read_text()))
        self.context.application.bot_data['coros_client'] = CorosClient(self.path, client=self.http)
        await _check_coros_authorization(self.context)
        self.bot.send_message.assert_awaited_once()
        self.http.post.assert_awaited_once()

    async def test_cancellation_waiting_for_token_lock_does_not_start_refresh(self):
        self.use_clock()
        fd = os.open(str(self.path) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            task = asyncio.create_task(_check_coros_authorization(self.context))
            await self.advance(5)
            self.http.post.assert_not_awaited()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertNotIn('refresh_pending', json.loads(self.path.read_text()))
            self.bot.send_message.assert_not_awaited()
            fcntl.flock(fd, fcntl.LOCK_UN)
            self.http.post.return_value = self.rotation()
            await _check_coros_authorization(self.context)
            self.http.post.assert_awaited_once()
            self.assertEqual('rotated', json.loads(self.path.read_text())['refresh_token'])
        finally:
            os.close(fd)

    async def test_job_queue_shutdown_finishes_during_hung_refresh_and_notifies(self):
        from telegram.ext import Application

        application = Application.builder().token('123:dummy').build()
        entered = asyncio.Event()
        async def post(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        self.http.post.side_effect = post
        async def job(_):
            await _check_coros_authorization(self.context)
        await application.job_queue.start()
        try:
            application.job_queue.run_once(job, 0)
            await asyncio.wait_for(entered.wait(), 2)
            self.use_clock()
            started = self.clock
            stopped = asyncio.create_task(application.job_queue.stop(wait=True))
            await self.advance(0)
            self.assertFalse(stopped.done())
            await self.advance(91)
            # JobQueue после завершения задания ожидает ещё один таймер остановки.
            for _ in range(10):
                await self.advance(0.1)
            self.assertTrue(stopped.done())
            await stopped
            self.assertLess(self.clock - started, self.stop_budget())
            self.bot.send_message.assert_awaited_once()
            self.assertIn('refresh_pending', json.loads(self.path.read_text()))
        finally:
            if application.job_queue.scheduler.running:
                await application.job_queue.stop()

    async def test_invalid_grant_between_check_and_snapshot_cannot_report_recovery(self):
        self.save_tokens({**self.tokens, 'expires_at': 10**12})
        self.state.coros_transition('temporary', 86400, 0)
        self.state.mark_coros_sent('temporary', 86400)
        self.state.record_mcp('healthy', 86500, 'g1')
        checked, release = asyncio.Event(), asyncio.Event()
        check = self.client.check_authorization
        async def pause_after_check():
            await check()
            checked.set()
            await release.wait()
        self.client.check_authorization = pause_after_check
        task = asyncio.create_task(_check_coros_authorization(self.context))
        await checked.wait()
        self.http.post.assert_not_awaited()
        other = CorosClient(self.path, client=self.http)
        self.http.post.return_value = httpx.Response(400, json={'error': 'invalid_grant'})
        with self.assertRaises(CorosAuthorizationError):
            await other._refresh(self.http, self.tokens)
        release.set()
        await task
        self.bot.send_message.assert_awaited_once()
        self.assertIn('требует внимания', self.bot.send_message.await_args.kwargs['text'])
        self.assertEqual('g1', json.loads(self.path.read_text())['generation'])
        self.http.post.assert_awaited_once()

    async def test_snapshot_rechecks_all_saved_errors_under_token_lock(self):
        for flags, category in (({'refresh_pending': {'id': 'pending'}}, 'authorization'),
                                ({'refresh_error': 'response'}, 'other'),
                                ({'temporary_error': {'since': 0}}, 'temporary')):
            with self.subTest(flags=flags):
                self.save_tokens({**self.tokens, 'expires_at': 10**12})
                self.state.record_mcp('healthy', 86500, 'g1')
                check = CorosClient.check_authorization
                async def concurrent_failure():
                    await check(self.client)
                    other = CorosClient(self.path)
                    async with other._lock():
                        other._save_tokens({**other._load_tokens(), **flags})
                self.client.check_authorization = concurrent_failure
                from tendura.telegram.notifications import _authorization_state
                result = await _authorization_state(self.client, self.state)
                self.assertEqual(category, result[0])
        self.http.post.assert_not_awaited()

    async def test_network_uncertainty_notifies_in_same_run(self):
        for failure in (httpx.ReadTimeout('private'), httpx.WriteError('private')):
            with self.subTest(failure=type(failure).__name__):
                self.save_tokens(self.tokens)
                self.context.application.bot_data['settings'].state_db = (
                    Path(self.tmp.name) / (type(failure).__name__ + '.db'))
                self.http.post.side_effect = failure
                self.bot.send_message.reset_mock()
                with patch('tendura.telegram.notifications.time.time', return_value=100):
                    await _check_coros_authorization(self.context)
                self.assertIn('refresh_pending', json.loads(self.path.read_text()))
                self.bot.send_message.assert_awaited_once()
                self.assertIn('требует внимания', self.bot.send_message.await_args.kwargs['text'])
                self.assertNotIn('private', self.bot.send_message.await_args.kwargs['text'])
                with patch('tendura.telegram.notifications.time.time', return_value=101):
                    await _check_coros_authorization(self.context)
                self.bot.send_message.assert_awaited_once()
        self.assertEqual(2, self.http.post.await_count)

    async def test_refresh_preserves_outage_and_recovers_only_after_mcp_success(self):
        self.state.record_mcp('temporary', 0, 'g1')
        self.assertTrue(self.state.coros_transition('temporary', 86400, 0))
        self.state.mark_coros_sent('temporary', 86400)
        self.http.post.return_value = self.rotation()
        with patch('tendura.telegram.notifications.time.time', return_value=86500):
            await _check_coros_authorization(self.context)
            self.assertEqual(('temporary', 0), await self.client.mcp_state())
            self.bot.send_message.assert_not_awaited()
            self.http.post.return_value = httpx.Response(503, request=httpx.Request('POST', 'https://example.org'))
            with self.assertRaises(CorosTemporaryError):
                await self.client.latest_activity(today=date(2026, 1, 1))
            self.assertEqual(('temporary', 0), await self.client.mcp_state())
            await _check_coros_authorization(self.context)
            self.bot.send_message.assert_not_awaited()
            self.http.post.return_value = self.response({'result': {'content': [{'text': '[]'}]}})
            await self.client.latest_activity(today=date(2026, 1, 1))
            await _check_coros_authorization(self.context)
            await _check_coros_authorization(self.context)
        self.bot.send_message.assert_awaited_once()
        self.assertIn('снова', self.bot.send_message.await_args.kwargs['text'])

    async def test_unknown_current_generation_cannot_close_reported_outage(self):
        for observation in (None, 'healthy'):
            with self.subTest(observation=observation):
                db = Path(self.tmp.name) / (str(observation) + '.db')
                self.state = NotificationState(db)
                self.context.application.bot_data['settings'].state_db = db
                self.assertTrue(self.state.coros_transition('temporary', 86400, 0))
                self.state.mark_coros_sent('temporary', 86400)
                if observation:
                    self.state.record_mcp(observation, 86500, 'g1')
                self.save_tokens({**self.tokens, 'generation': 'g2', 'expires_at': 1000000})
                with patch('tendura.telegram.notifications.time.time', return_value=86501):
                    await _check_coros_authorization(self.context)
                self.bot.send_message.assert_not_awaited()
                if observation:
                    self.assertEqual(('unknown', 86500), await self.client.mcp_state(self.state))
                else:
                    self.assertIsNone(await self.client.mcp_state(self.state))
                # Проверяем и сохранённый переход, а не только отсутствие отправки.
                self.assertTrue(self.state.coros_transition('healthy', 86502))

    async def test_legacy_outage_survives_migration_restart_and_new_failure(self):
        db = self.context.application.bot_data['settings'].state_db
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute('CREATE TABLE coros_mcp (id INTEGER PRIMARY KEY, category TEXT, since REAL)')
            connection.execute("INSERT INTO coros_mcp VALUES (1, 'temporary', 0)")
        self.save_tokens({'client_id': 'id', 'access_token': 'old', 'refresh_token': 'r'})
        self.http.post.return_value = self.rotation()
        with patch('tendura.telegram.notifications.time.time', return_value=86500):
            await _check_coros_authorization(self.context)
            self.bot.send_message.assert_awaited_once()
            self.assertIn('длительное время', self.bot.send_message.await_args.kwargs['text'])
            restarted = CorosClient(self.path, client=self.http, state=NotificationState(db))
            self.context.application.bot_data['coros_client'] = restarted
            await _check_coros_authorization(self.context)
            self.assertEqual(('temporary', 0), await restarted.mcp_state())
            self.http.post.return_value = httpx.Response(503, request=httpx.Request('POST', 'https://example.org'))
            with self.assertRaises(CorosTemporaryError):
                await restarted.latest_activity(today=date(2026, 1, 1))
            self.assertEqual(('temporary', 0), await restarted.mcp_state())
            await _check_coros_authorization(self.context)
            self.bot.send_message.assert_awaited_once()
            self.http.post.return_value = self.response({'result': {'content': [{'text': '[]'}]}})
            await restarted.latest_activity(today=date(2026, 1, 1))
            await _check_coros_authorization(self.context)
        self.assertEqual(2, self.bot.send_message.await_count)
        self.assertIn('снова', self.bot.send_message.await_args.kwargs['text'])
