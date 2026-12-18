import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tendura.coros.client import CorosAuthorizationError, CorosTemporaryError
from tendura.telegram.bot import CommentDraft, _offer_coros_activities
from tendura.telegram.notifications import _check_coros_authorization


class CorosNotificationsTest(unittest.IsolatedAsyncioTestCase):
    async def test_command_explains_error_without_exception_details(self):
        from datetime import date, timezone
        message = SimpleNamespace(reply_text=AsyncMock())
        settings = SimpleNamespace(allowed_telegram_id=42, timezone=timezone.utc)
        client = SimpleNamespace(activities_on=AsyncMock(side_effect=CorosAuthorizationError('secret')))
        context = SimpleNamespace(application=SimpleNamespace(bot_data={'settings': settings, 'coros_client': client}), user_data={})
        workout = SimpleNamespace(date=date(2026, 7, 20))
        await _offer_coros_activities(message, context, CommentDraft("token", None), workout)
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
                from tendura.core.notification_state import NotificationState
                NotificationState(settings.state_db).record_mcp('healthy', 100)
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
    async def test_detail_failures_preserve_outage_until_full_operation_succeeds(self):
        import asyncio
        import json
        from datetime import date
        import httpx
        from tendura.coros.client import CorosClient
        from tendura.core.notification_state import NotificationState

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            tokens = path / 'tokens.json'
            tokens.write_text(json.dumps({'client_id': 'id', 'access_token': 'a', 'refresh_token': 'r'}))
            tokens.chmod(0o600)
            state = NotificationState(path / 'state.db')
            entered, release = asyncio.Event(), asyncio.Event()
            detail_ok = False
            async def post(url, *, json, headers):
                if json['params']['name'] == 'queryActivitySummary':
                    entered.set()
                    await release.wait()
                    if not detail_ok:
                        return httpx.Response(503, request=httpx.Request('POST', url))
                    text = 'Workout Note: done'
                else:
                    text = '1. Run — 2026-01-01\nLabelId: 1 | SportType: 1'
                return httpx.Response(200, json={'result': {'content': [{'text': text}]}}, request=httpx.Request('POST', url))
            client = CorosClient(tokens, client=SimpleNamespace(post=post), state=state)
            for now in (100, 86500):
                entered.clear()
                release.clear()
                with patch('tendura.coros.client.time.time', return_value=now):
                    task = asyncio.create_task(client.latest_activity(today=date(2026, 1, 1)))
                    await entered.wait()
                    if now > 100:
                        self.assertEqual(('temporary', 100), state.mcp_state())
                    release.set()
                    with self.assertRaises(CorosTemporaryError):
                        await task
            self.assertEqual(('temporary', 100), state.mcp_state())
            self.assertTrue(state.coros_transition('temporary', 86500, state.mcp_state()[1]))
            detail_ok = True
            await client.latest_activity(today=date(2026, 1, 1))
            self.assertEqual('healthy', state.mcp_state()[0])

    async def test_sqlite_failure_reports_local_error_for_success_and_mcp_failure(self):
        import json
        import sqlite3
        from datetime import date, timezone
        import httpx
        from tendura.coros.client import CorosClient, CorosLocalError

        state = SimpleNamespace(record_mcp=unittest.mock.Mock(side_effect=sqlite3.OperationalError('disk full')))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tokens = Path(directory.name) / 'tokens.json'
        tokens.write_text(json.dumps({'client_id': 'id', 'access_token': 'a', 'refresh_token': 'r', 'generation': 'g'}))
        tokens.chmod(0o600)
        response = httpx.Response(200, json={'result': {'content': [{'text': '[]'}]}}, request=httpx.Request('POST', 'https://example.org'))
        http = SimpleNamespace(post=AsyncMock(return_value=response))
        client = CorosClient(tokens, client=http, state=state)
        settings = SimpleNamespace(allowed_telegram_id=42, timezone=timezone.utc)
        message = SimpleNamespace(reply_text=AsyncMock())
        context = SimpleNamespace(application=SimpleNamespace(bot_data={'settings': settings, 'coros_client': client}), user_data={})
        workout = SimpleNamespace(date=date(2026, 1, 1))
        for failure in (None, httpx.ConnectError('network failure')):
            http.post.side_effect = failure
            with self.assertRaises(CorosLocalError) as raised:
                await client.latest_activity(today=date(2026, 1, 1))
            self.assertIsInstance(raised.exception.__cause__, sqlite3.OperationalError)
            if failure:
                self.assertIsInstance(raised.exception.__cause__.__context__, CorosTemporaryError)
            await _offer_coros_activities(message, context, CommentDraft("token", None), workout)
            self.assertIn('локальное состояние COROS', message.reply_text.await_args.args[0])
            self.assertNotIn('disk full', message.reply_text.await_args.args[0])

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
    async def test_observation_and_delivery_are_serialized(self):
        import asyncio
        with tempfile.TemporaryDirectory() as directory:
            settings = SimpleNamespace(state_db=Path(directory) / 'state.db', allowed_telegram_id=42)
            entered, release = asyncio.Event(), asyncio.Event()
            async def healthy():
                entered.set()
                await release.wait()
            first = SimpleNamespace(check_authorization=AsyncMock(side_effect=healthy))
            second = SimpleNamespace(check_authorization=AsyncMock(side_effect=CorosAuthorizationError('error')))
            bot = SimpleNamespace(send_message=AsyncMock())
            def context(client):
                return SimpleNamespace(application=SimpleNamespace(bot_data={'settings': settings, 'coros_client': client}), bot=bot)
            task_a = asyncio.create_task(_check_coros_authorization(context(first)))
            await entered.wait()
            task_b = asyncio.create_task(_check_coros_authorization(context(second)))
            await asyncio.sleep(0.1)
            second.check_authorization.assert_not_awaited()
            release.set()
            await asyncio.gather(task_a, task_b)
            self.assertEqual(1, bot.send_message.await_count)
            self.assertIn('требует внимания', bot.send_message.await_args.kwargs['text'])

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

class CorosGenerationTest(unittest.IsolatedAsyncioTestCase):
    async def test_migration_lock_timeout_does_not_replace_new_observation(self):
        import asyncio
        import json
        from contextlib import asynccontextmanager
        from datetime import date
        import httpx
        from tendura.coros.client import CorosClient
        from tendura.core.notification_state import NotificationState

        for new_fails in (False, True):
            with self.subTest(new_fails=new_fails), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                token_file = path / 'tokens.json'
                token_file.write_text(json.dumps({'client_id': 'id', 'access_token': 'a', 'refresh_token': 'r'}))
                token_file.chmod(0o600)
                state = NotificationState(path / 'state.db')
                entered, release = asyncio.Event(), asyncio.Event()
                response = httpx.Response(503 if new_fails else 200, json={'result': {'content': [{'text': '[]'}]}}, request=httpx.Request('POST', 'https://example.org'))
                http = SimpleNamespace(post=AsyncMock(return_value=response))
                first = CorosClient(token_file, client=http, state=state)
                second = CorosClient(token_file, client=http, state=state)

                @asynccontextmanager
                async def timed_out_lock():
                    entered.set()
                    await release.wait()
                    raise CorosTemporaryError('lock timeout')
                    yield

                first._lock = timed_out_lock
                task = asyncio.create_task(first.latest_activity(today=date(2026, 1, 1)))
                await entered.wait()
                self.assertIsNone(state.mcp_state())
                if new_fails:
                    with self.assertRaises(CorosTemporaryError):
                        await second.latest_activity(today=date(2026, 1, 1))
                else:
                    await second.latest_activity(today=date(2026, 1, 1))
                expected = await second.mcp_state()
                release.set()
                with self.assertRaisesRegex(CorosTemporaryError, 'lock timeout'):
                    await task
                self.assertEqual(expected, state.mcp_state())
                self.assertEqual(expected, await second.mcp_state())
                self.assertEqual('temporary' if new_fails else 'healthy', expected[0])
                self.assertEqual(1, http.post.await_count)

    async def test_empty_observation_does_not_publish_success_or_failure(self):
        from datetime import date
        from tendura.coros.client import CorosClient
        from tendura.core.notification_state import NotificationState

        with tempfile.TemporaryDirectory() as directory:
            state = NotificationState(Path(directory) / 'state.db')
            client = CorosClient(Path(directory) / 'unused', state=state)
            for initial in (None, 'healthy', 'temporary'):
                for failure in (False, True):
                    with self.subTest(initial=initial, failure=failure):
                        if initial is not None:
                            state.record_mcp(initial, 100, 'current')
                        before = state.mcp_state()
                        client._latest_activity = AsyncMock(return_value=None, side_effect=CorosTemporaryError('before MCP') if failure else None)
                        if failure:
                            with self.assertRaises(CorosTemporaryError):
                                await client.latest_activity(today=date(2026, 1, 1))
                        else:
                            self.assertIsNone(await client.latest_activity(today=date(2026, 1, 1)))
                        self.assertEqual(before, state.mcp_state())

    async def test_late_old_generation_results_cannot_replace_current_result(self):
        import asyncio
        import json
        from datetime import date
        import httpx
        from tendura.coros.client import CorosClient
        from tendura.core.notification_state import NotificationState

        for old_fails in (True, False):
            with self.subTest(old_fails=old_fails), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                token_file = path / 'tokens.json'
                def save(generation):
                    token_file.write_text(json.dumps({'client_id': 'id', 'access_token': generation,
                                                      'refresh_token': 'r', 'generation': generation}))
                    token_file.chmod(0o600)
                save('old')
                state = NotificationState(path / 'state.db')
                entered, release = asyncio.Event(), asyncio.Event()
                async def post(url, *, json, headers):
                    old = headers['Authorization'] == 'Bearer old'
                    if old:
                        entered.set()
                        await release.wait()
                    if old == old_fails:
                        return httpx.Response(503, request=httpx.Request('POST', url))
                    return httpx.Response(200, json={'result': {'content': [{'text': '[]'}]}}, request=httpx.Request('POST', url))
                first = CorosClient(token_file, client=SimpleNamespace(post=post), state=state)
                second = CorosClient(token_file, client=SimpleNamespace(post=post), state=state)
                async def run(client):
                    try:
                        await client.latest_activity(today=date(2026, 1, 1))
                    except CorosTemporaryError:
                        pass
                task = asyncio.create_task(run(first))
                await entered.wait()
                save('new')
                await run(second)
                release.set()
                await task
                self.assertEqual('healthy' if old_fails else 'temporary', state.mcp_state()[0])
                self.assertEqual(state.mcp_state(), await second.mcp_state())

    async def test_refresh_then_second_request_failure_belongs_to_new_generation(self):
        import json
        from datetime import date
        import httpx
        from tendura.coros.client import CorosClient, TOKEN_URL
        from tendura.core.notification_state import NotificationState

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            token_file = path / 'tokens.json'
            token_file.write_text(json.dumps({'client_id': 'id', 'access_token': 'old', 'refresh_token': 'r'}))
            token_file.chmod(0o600)
            state = NotificationState(path / 'state.db')
            async def post(url, **kwargs):
                request = httpx.Request('POST', url)
                if url == TOKEN_URL:
                    return httpx.Response(200, json={'access_token': 'new', 'refresh_token': 'new-r', 'expires_in': 3600}, request=request)
                name = kwargs['json']['params']['name']
                if name == 'querySportRecords':
                    text = '1. Run — 2026-01-01\nLabelId: 1 | SportType: 1'
                    return httpx.Response(200, json={'result': {'content': [{'text': text}]}}, request=request)
                if kwargs['headers']['Authorization'] == 'Bearer old':
                    return httpx.Response(401, request=request)
                return httpx.Response(503, request=request)
            client = CorosClient(token_file, client=SimpleNamespace(post=post), state=state)
            with self.assertRaises(CorosTemporaryError):
                await client.latest_activity(today=date(2026, 1, 1))
            self.assertEqual('temporary', (await client.mcp_state())[0])


class CorosDeliveryTimeoutTest(unittest.IsolatedAsyncioTestCase):
    async def test_job_queue_shutdown_finishes_with_held_lock(self):
        import asyncio
        import fcntl
        import os
        from telegram.ext import Application

        with tempfile.TemporaryDirectory() as directory:
            settings = SimpleNamespace(state_db=Path(directory) / 'state.db', allowed_telegram_id=42)
            fd = os.open(str(settings.state_db) + '.coros-notifications.lock', os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            entered = asyncio.Event()
            client = SimpleNamespace(check_authorization=AsyncMock())
            bot = SimpleNamespace(send_message=AsyncMock())
            context = SimpleNamespace(application=SimpleNamespace(bot_data={'settings': settings, 'coros_client': client}), bot=bot)
            application = Application.builder().token('123:dummy').build()
            async def job(_):
                entered.set()
                await _check_coros_authorization(context)
            try:
                with patch('tendura.telegram.notifications.COROS_DELIVERY_TIMEOUT', 0.15):
                    await application.job_queue.start()
                    application.job_queue.run_once(job, 0)
                    await asyncio.wait_for(entered.wait(), 2)
                    await asyncio.wait_for(application.job_queue.stop(wait=True), 2)
                client.check_authorization.assert_not_awaited()
                bot.send_message.assert_not_awaited()
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    async def test_timeout_in_send_releases_lock_and_does_not_mark_sent(self):
        import asyncio
        with tempfile.TemporaryDirectory() as directory:
            settings = SimpleNamespace(state_db=Path(directory) / 'state.db', allowed_telegram_id=42)
            client = SimpleNamespace(check_authorization=AsyncMock(side_effect=CorosAuthorizationError('error')))
            async def blocked(**kwargs):
                await asyncio.Event().wait()
            bot = SimpleNamespace(send_message=AsyncMock(side_effect=blocked))
            context = SimpleNamespace(application=SimpleNamespace(bot_data={'settings': settings, 'coros_client': client}), bot=bot)
            with patch('tendura.telegram.notifications.COROS_DELIVERY_TIMEOUT', 0.1):
                await _check_coros_authorization(context)
            bot.send_message.side_effect = None
            await asyncio.wait_for(_check_coros_authorization(context), 2)
            await _check_coros_authorization(context)
            self.assertEqual(2, bot.send_message.await_count)


def _stale_mcp_process(directory, entered, release, result):
    import asyncio
    from datetime import date
    import httpx
    from tendura.coros.client import CorosClient
    from tendura.core.notification_state import NotificationState

    async def run():
        path = Path(directory)
        async def post(url, **kwargs):
            entered.set()
            await asyncio.to_thread(release.wait)
            return httpx.Response(503, request=httpx.Request('POST', url))
        client = CorosClient(path / 'tokens.json', client=SimpleNamespace(post=post), state=NotificationState(path / 'state.db'))
        try:
            await client.latest_activity(today=date(2026, 1, 1))
        except CorosTemporaryError:
            result.put('done')
    asyncio.run(run())


class CorosGenerationProcessTest(unittest.IsolatedAsyncioTestCase):
    async def test_other_process_cannot_publish_old_generation_after_oauth(self):
        import asyncio
        import json
        import multiprocessing
        from datetime import date
        import httpx
        from tendura.coros.client import CorosClient
        from tendura.core.notification_state import NotificationState

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            token_file = path / 'tokens.json'
            old = {'client_id': 'id', 'access_token': 'old', 'refresh_token': 'r', 'generation': 'old'}
            token_file.write_text(json.dumps(old))
            token_file.chmod(0o600)
            ctx = multiprocessing.get_context('spawn')
            entered, release, result = ctx.Event(), ctx.Event(), ctx.Queue()
            process = ctx.Process(target=_stale_mcp_process, args=(directory, entered, release, result))
            process.start()
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                state = NotificationState(path / 'state.db')
                response = httpx.Response(200, json={'result': {'content': [{'text': '[]'}]}}, request=httpx.Request('POST', 'https://example.org'))
                client = CorosClient(token_file, client=SimpleNamespace(post=AsyncMock(return_value=response)), state=state)
                async with client._lock():
                    client._save_tokens({**old, 'generation': 'new', 'access_token': 'new'})
                await client.latest_activity(today=date(2026, 1, 1))
                release.set()
                self.assertEqual('done', await asyncio.to_thread(result.get, True, 5))
                await asyncio.to_thread(process.join, 5)
                self.assertEqual(0, process.exitcode)
                self.assertEqual('healthy', (await client.mcp_state())[0])
            finally:
                release.set()
                if process.is_alive():
                    process.terminate()
                    await asyncio.to_thread(process.join, 5)

    async def test_old_database_and_legacy_token_are_migrated(self):
        import json
        import sqlite3
        from datetime import date
        import httpx
        from tendura.coros.client import CorosClient
        from tendura.core.notification_state import NotificationState

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            token_file = path / 'tokens.json'
            token_file.write_text(json.dumps({'client_id': 'id', 'access_token': 'a', 'refresh_token': 'r'}))
            token_file.chmod(0o600)
            db = path / 'state.db'
            connection = sqlite3.connect(db)
            try:
                with connection:
                    connection.execute('CREATE TABLE coros_mcp (id INTEGER PRIMARY KEY, category TEXT, since REAL)')
                    connection.execute("INSERT INTO coros_mcp VALUES (1, 'temporary', 1)")
            finally:
                connection.close()
            state = NotificationState(db)
            response = httpx.Response(503, request=httpx.Request('POST', 'https://example.org'))
            client = CorosClient(token_file, client=SimpleNamespace(post=AsyncMock(return_value=response)), state=state)
            with self.assertRaises(CorosTemporaryError):
                await client.latest_activity(today=date(2026, 1, 1))
            self.assertEqual('temporary', (await client.mcp_state())[0])
            self.assertEqual(('temporary', 1), state.mcp_state())
