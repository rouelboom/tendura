from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from tendura.coros.client import (
    CorosAuthorizationError, CorosClient, CorosLocalError, CorosResponseError,
    CorosTemporaryError, CorosUncertainError,
)
from tendura.telegram.notifications import _check_coros_authorization, schedule_daily_notifications


class AuthorizationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'tokens.json'
        self.path.write_text(json.dumps({'client_id': 'client', 'access_token': 'old', 'refresh_token': 'old-refresh'}))
        self.path.chmod(0o600)
        self.http = AsyncMock()
        self.client = CorosClient(self.path, client=self.http)

    def read(self):
        return json.loads(self.path.read_text())

    def response(self, body, status=200):
        return httpx.Response(status, json=body)

    async def test_migration_rotation_and_expiry(self):
        self.http.post.return_value = self.response({'access_token': 'new', 'refresh_token': 'rotated', 'expires_in': 1000})
        with patch('tendura.coros.client.time.time', return_value=10000):
            await self.client.check_authorization()
            await self.client.check_authorization()
        state = self.read()
        self.assertEqual(('new', 'rotated', 11000), (state['access_token'], state['refresh_token'], state['expires_at']))
        self.assertEqual(0o600, self.path.stat().st_mode & 0o777)
        self.assertEqual(1, self.http.post.await_count)
        with patch('tendura.coros.client.time.time', return_value=10750):
            await self.client.check_authorization()
        self.assertEqual(2, self.http.post.await_count)

    async def test_missing_expiry_migrates_only_once_across_restart(self):
        self.http.post.return_value = self.response({'access_token': 'new', 'refresh_token': 'new-refresh'})
        await self.client.check_authorization()
        await CorosClient(self.path, client=self.http).check_authorization()
        self.assertEqual(1, self.http.post.await_count)
        self.assertIsNone(self.read()['expires_at'])

    async def test_concurrent_checks_and_401_use_one_refresh(self):
        async def post(*args, **kwargs):
            await asyncio.sleep(0.05)
            return self.response({'access_token': 'new', 'refresh_token': 'rotated', 'expires_in': 1000})
        self.http.post.side_effect = post
        old = self.client._load_tokens()
        await asyncio.gather(self.client.check_authorization(), CorosClient(self.path)._refresh(self.http, old))
        self.assertEqual(1, self.http.post.await_count)

    async def test_uncertain_outcomes_block_restart(self):
        for outcome in (httpx.ReadTimeout('secret'), self.response({}, 429), self.response({}, 503), self.response({'access_token': 'new'})):
            with self.subTest(outcome=type(outcome).__name__):
                self.setUp()
                self.http.post.side_effect = outcome if isinstance(outcome, Exception) else None
                self.http.post.return_value = outcome
                with self.assertRaises(CorosUncertainError):
                    await self.client.check_authorization()
                with self.assertRaises(CorosUncertainError):
                    await CorosClient(self.path, client=self.http).check_authorization()
                self.assertEqual(1, self.http.post.await_count)
                self.assertIn('refresh_pending', self.read())

    async def test_invalid_grant_and_other_400(self):
        for body, error in (({'error': 'invalid_grant'}, CorosAuthorizationError), ({'error': 'invalid_client'}, CorosResponseError)):
            with self.subTest(body=body):
                self.setUp()
                self.http.post.return_value = self.response(body, 400)
                with self.assertRaises(error):
                    await self.client.check_authorization()
                with self.assertRaises((CorosAuthorizationError, CorosUncertainError)):
                    await self.client.check_authorization()
                self.assertEqual(1, self.http.post.await_count)

    async def test_connect_failure_has_bounded_retries(self):
        self.http.post.side_effect = httpx.ConnectError('secret')
        with patch('tendura.coros.client.asyncio.sleep', new=AsyncMock()), patch('tendura.coros.client.time.time', return_value=1234):
            with self.assertRaises(CorosTemporaryError):
                await self.client.check_authorization()
        self.assertEqual(3, self.http.post.await_count)
        self.assertNotIn('refresh_pending', self.read())
        self.assertEqual({'category': 'connection', 'since': 1234}, self.read()['temporary_error'])
        with patch('tendura.coros.client.asyncio.sleep', new=AsyncMock()), patch('tendura.coros.client.time.time', return_value=5678):
            with self.assertRaises(CorosTemporaryError):
                await CorosClient(self.path, client=self.http).check_authorization()
        self.assertEqual({'category': 'connection', 'since': 1234}, self.read()['temporary_error'])
        self.assertNotIn('secret', self.path.read_text())
        self.http.post.side_effect = None
        self.http.post.return_value = self.response({'access_token': 'new', 'refresh_token': 'rotated', 'expires_in': 1000})
        await CorosClient(self.path, client=self.http).check_authorization()
        self.assertNotIn('temporary_error', self.read())

    async def test_write_failure_prevents_send_and_failure_after_send_leaves_pending(self):
        original = self.client._save_tokens
        calls = 0
        def save(state):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise CorosLocalError('write failed')
            original(state)
        with patch.object(self.client, '_save_tokens', side_effect=save):
            with self.assertRaises(CorosLocalError):
                await self.client.check_authorization()
        self.http.post.assert_not_awaited()
        self.http.post.return_value = self.response({'access_token': 'new', 'refresh_token': 'rotated'})
        calls = 0
        with patch.object(self.client, '_save_tokens', side_effect=save):
            with self.assertRaises(CorosLocalError):
                await self.client.check_authorization()
        self.assertIn('refresh_pending', self.read())
        with self.assertRaises(CorosUncertainError):
            await CorosClient(self.path, client=self.http).check_authorization()
        self.assertEqual(1, self.http.post.await_count)

    async def test_background_job_absorbs_typed_error(self):
        client = AsyncMock()
        client.check_authorization.side_effect = CorosLocalError('safe')
        context = type('Context', (), {'application': type('App', (), {'bot_data': {'coros_client': client}})()})()
        await _check_coros_authorization(context)
        client.check_authorization.assert_awaited_once()


class LockProcessTest(unittest.TestCase):
    def test_two_processes_share_lock_and_reread_state(self):
        import multiprocessing
        import time

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'tokens.json'
            path.write_text(json.dumps({'client_id': 'client', 'access_token': 'old', 'refresh_token': 'old-refresh'}))
            path.chmod(0o600)
            counter = Path(directory) / 'calls'
            def worker():
                async def post(*args, **kwargs):
                    with counter.open('a') as file:
                        file.write('call\n')
                    await asyncio.sleep(0.15)
                    return httpx.Response(200, json={'access_token': 'new', 'refresh_token': 'rotated', 'expires_in': 1000})
                http = AsyncMock()
                http.post.side_effect = post
                asyncio.run(CorosClient(path, client=http).check_authorization())
            context = multiprocessing.get_context('fork')
            processes = [context.Process(target=worker) for _ in range(2)]
            for process in processes:
                process.start()
            for process in processes:
                process.join(5)
                self.assertEqual(0, process.exitcode)
            self.assertEqual(['call'], counter.read_text().splitlines())


class DurabilityTest(AuthorizationTest):
    async def test_marker_fsync_failure_never_sends(self):
        original = self.client._save_tokens
        count = 0
        def save(state):
            nonlocal count
            count += 1
            if count == 2:
                with patch('tendura.coros.client.os.fsync', side_effect=OSError('disk')):
                    original(state)
            else:
                original(state)
        with patch.object(self.client, '_save_tokens', side_effect=save):
            with self.assertRaises(CorosLocalError):
                await self.client.check_authorization()
        self.http.post.assert_not_awaited()

    async def test_cancellation_after_send_keeps_pending(self):
        async def post(*args, **kwargs):
            raise asyncio.CancelledError
        self.http.post.side_effect = post
        with self.assertRaises(asyncio.CancelledError):
            await self.client.check_authorization()
        with self.assertRaises(CorosUncertainError):
            await CorosClient(self.path, client=self.http).check_authorization()
        self.assertEqual(1, self.http.post.await_count)

    async def test_directory_sync_failure_after_result_is_recovered_safely(self):
        self.http.post.return_value = self.response({'access_token': 'new', 'refresh_token': 'rotated', 'expires_in': 1000})
        original = self.client._save_tokens
        count = 0
        def save(state):
            nonlocal count
            count += 1
            if count == 3:
                fsync = os.fsync
                sync_count = 0
                def fail_directory(fd):
                    nonlocal sync_count
                    sync_count += 1
                    if sync_count == 2:
                        raise OSError('disk')
                    fsync(fd)
                with patch('tendura.coros.client.os.fsync', side_effect=fail_directory):
                    original(state)
            else:
                original(state)
        with patch.object(self.client, '_save_tokens', side_effect=save):
            with self.assertRaises(CorosLocalError):
                await self.client.check_authorization()
        restarted = CorosClient(self.path, client=self.http)
        with patch('tendura.coros.client.os.fsync', side_effect=OSError('disk')):
            with self.assertRaises(CorosLocalError):
                await restarted.check_authorization()
        self.assertEqual(1, self.http.post.await_count)
        with patch('tendura.coros.client.os.fsync', wraps=os.fsync) as sync:
            await CorosClient(self.path, client=self.http).check_authorization()
            sync.assert_called_once()
        self.assertEqual(1, self.http.post.await_count)
        self.assertEqual('rotated', self.read()['refresh_token'])

    async def test_restart_with_pending_blocks_stale_request(self):
        state = self.read()
        state.update(generation='new-generation', migration_done=True, expires_at=None,
                     lifetime=None, refresh_pending={'id': 'operation', 'generation': 'new-generation'})
        self.client._save_tokens(state)
        with self.assertRaises(CorosUncertainError):
            await CorosClient(self.path, client=self.http)._refresh(
                self.http, {'access_token': 'stale', 'generation': 'old-generation'}
            )
        self.http.post.assert_not_awaited()


class SchedulingTest(unittest.TestCase):
    def test_registers_startup_and_daily_checks(self):
        from datetime import time, timezone
        from types import SimpleNamespace
        from unittest.mock import Mock

        queue = Mock()
        settings = SimpleNamespace(notification_time=time(7), timezone=timezone.utc)
        app = SimpleNamespace(bot_data={"settings": settings}, job_queue=queue)
        schedule_daily_notifications(app)
        self.assertEqual("coros-startup", queue.run_once.call_args.kwargs["name"])
        self.assertEqual(0, queue.run_once.call_args.kwargs["when"])
        names = [call.kwargs["name"] for call in queue.run_daily.call_args_list]
        self.assertIn("coros-authorization", names)
        self.assertIn("daily-workouts", names)


class SchedulingBehaviorTest(unittest.IsolatedAsyncioTestCase):
    async def test_startup_check_runs_after_delayed_queue_start(self):
        from datetime import time, timezone
        from types import SimpleNamespace
        from telegram.ext import Application

        app = Application.builder().token('123:dummy').build()
        client = AsyncMock()
        app.bot_data.update(settings=SimpleNamespace(notification_time=time(7), timezone=timezone.utc),
                            coros_client=client)
        schedule_daily_notifications(app)
        await asyncio.sleep(1.2)
        await app.job_queue.start()
        try:
            for _ in range(50):
                if client.check_authorization.await_count:
                    break
                await asyncio.sleep(0.01)
            client.check_authorization.assert_awaited_once()
        finally:
            await app.job_queue.stop()
