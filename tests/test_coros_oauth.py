from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, Mock, patch

import httpx

from tendura.config import ConfigurationError, Settings
from tendura.coros.client import CorosClient, CorosLocalError
from tendura.coros.oauth import CallbackServer, CorosOAuth
from tendura.telegram.bot import _coros_connect, _coros_cancel


class OAuthTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'auth.json'
        self.path.write_text(json.dumps({'client_id': 'client', 'access_token': 'old', 'refresh_token': 'old-refresh'}))
        self.path.chmod(0o600)
        self.now = 1000
        self.http = SimpleNamespace(post=AsyncMock(return_value=httpx.Response(200, json={
            'access_token': 'new-secret', 'refresh_token': 'new-refresh', 'scope': 'mcp.tools offline_access', 'expires_in': 1000,
        })))
        self.oauth = CorosOAuth(CorosClient(self.path), 'https://example.org/callback', http=self.http, clock=lambda: self.now)

    def read(self):
        return json.loads(self.path.read_text())

    async def start(self):
        return {k: v[0] for k, v in parse_qs(urlsplit(await self.oauth.start()).query).items()}

    async def test_success_pkce_state_and_replay(self):
        a = await self.start()
        session = self.read()['oauth_session']
        expected = base64.urlsafe_b64encode(hashlib.sha256(session['verifier'].encode()).digest()).rstrip(b'=').decode()
        self.assertEqual(expected, a['code_challenge'])
        self.assertEqual('S256', a['code_challenge_method'])
        self.assertEqual({'mcp.tools', 'offline_access'}, set(a['scope'].split()))
        self.assertGreaterEqual(len(a['state']), 32)
        self.assertNotIn(session['verifier'], str(a))
        self.assertTrue(await self.oauth.callback(a['state'], 'code-secret'))
        self.assertFalse(await self.oauth.callback(a['state'], 'code-secret'))
        self.assertEqual('new-secret', self.read()['access_token'])
        self.assertEqual(0o600, self.path.stat().st_mode & 0o777)
        self.assertEqual([self.path.name, self.path.name + '.lock'], sorted(p.name for p in self.path.parent.iterdir()))
        sent = self.http.post.await_args.kwargs['data']
        self.assertEqual('https://example.org/callback', sent['redirect_uri'])
        self.assertEqual(session['verifier'], sent['code_verifier'])

    async def test_error_expiry_scope_cancel_and_repeat(self):
        a = await self.start()
        self.assertFalse(await self.oauth.callback('wrong', 'code'))
        self.now += 600
        self.assertFalse(await self.oauth.callback(a['state'], 'code'))
        b = await self.start()
        self.assertNotEqual(a['state'], b['state'])
        self.http.post.return_value = httpx.Response(200, json={'access_token': 'bad', 'refresh_token': 'bad', 'scope': 'mcp.tools'})
        self.assertFalse(await self.oauth.callback(b['state'], 'code'))
        self.assertFalse(await self.oauth.callback(b['state'], 'code'))
        c = await self.start()
        await self.oauth.cancel()
        self.assertFalse(await self.oauth.callback(c['state'], 'code'))
        self.assertEqual('old', self.read()['access_token'])

    async def test_exchange_failure_restart_and_atomic_cleanup(self):
        a = await self.start()
        self.http.post.side_effect = httpx.ReadTimeout('secret-code')
        self.assertFalse(await self.oauth.callback(a['state'], 'secret-code'))
        restarted = CorosOAuth(CorosClient(self.path), self.oauth.redirect_uri, http=self.http, clock=lambda: self.now)
        self.assertFalse(await restarted.callback(a['state'], 'secret-code'))
        self.assertEqual('old', self.read()['access_token'])
        with patch('tendura.coros.client.os.replace', side_effect=OSError('failed')):
            with self.assertRaises(CorosLocalError):
                await self.oauth.start()
        self.assertEqual('old', self.read()['access_token'])
        self.assertFalse(list(self.path.parent.glob('.coros-*')))
        stale = self.path.parent / (self.oauth.client._temp_prefix + 'interrupted')
        stale.write_text('secret')
        stale.chmod(0o600)
        d = await self.start()
        self.assertFalse(stale.exists())
        self.assertFalse(await self.oauth.callback(d['state'], None))
        self.assertEqual('old', self.read()['access_token'])

    async def test_race_new_session_cancel_and_refresh(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def exchange(*args, **kwargs):
            if kwargs['data']['code'] == 'A':
                entered.set()
                await release.wait()
            return httpx.Response(200, json={'access_token': kwargs['data']['code'], 'refresh_token': 'refresh'})
        self.http.post.side_effect = exchange
        a = await self.start()
        task = asyncio.create_task(self.oauth.callback(a['state'], 'A'))
        await entered.wait()
        b = await self.start()
        self.assertTrue(await self.oauth.callback(b['state'], 'B'))
        release.set()
        self.assertFalse(await task)
        self.assertEqual('B', self.read()['access_token'])
        entered.clear(); release.clear()
        c = await self.start()
        task = asyncio.create_task(self.oauth.callback(c['state'], 'A'))
        await entered.wait()
        await self.oauth.cancel()
        release.set()
        self.assertFalse(await task)
        entered.clear(); release.clear()
        d = await self.start()
        task = asyncio.create_task(self.oauth.callback(d['state'], 'A'))
        await entered.wait()
        async with self.oauth.client._lock():
            current = self.read()
            current['generation'] = 'refresh-generation'
            self.oauth.client._save_tokens(current)
        release.set()
        self.assertFalse(await task)
        self.assertEqual('B', self.read()['access_token'])

    async def test_http_callback_never_echoes_query(self):
        server = CallbackServer(self.oauth, 0)
        reader = SimpleNamespace(readuntil=AsyncMock(return_value=b'GET /callback?code=secret-code&state=secret-state HTTP/1.1\r\nHost: local\r\n\r\n'))
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock())
        await server._handle(reader, writer)
        response = writer.write.call_args.args[0]
        self.assertIn(b'303 See Other', response)
        self.assertIn(b'Cache-Control: no-store', response)
        self.assertIn(b'Referrer-Policy: no-referrer', response)
        self.assertNotIn(b'secret', response)
        server.oauth.callback = AsyncMock(side_effect=RuntimeError('secret-code secret-state'))
        await server._handle(reader, writer)
        self.assertNotIn(b'secret', writer.write.call_args.args[0])

    async def test_private_chat_only(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        context = SimpleNamespace(application=SimpleNamespace(bot_data={'settings': SimpleNamespace(allowed_telegram_id=42), 'coros_oauth': self.oauth}))
        for user, chat, kind in [(42, -1, 'group'), (43, 43, 'private'), (42, 43, 'private')]:
            update = SimpleNamespace(effective_user=SimpleNamespace(id=user), effective_chat=SimpleNamespace(id=chat, type=kind), effective_message=message)
            await _coros_connect(update, context)
            await _coros_cancel(update, context)
        self.assertNotIn('oauth_session', self.read())
        self.assertNotIn('https://mcpeu', str(message.reply_text.call_args_list))
        update = SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_chat=SimpleNamespace(id=42, type='private'), effective_message=message)
        await _coros_connect(update, context)
        self.assertIn('oauth_session', self.read())


class OAuthLifecycleTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = OAuthTest.asyncSetUp
    read = OAuthTest.read
    start = OAuthTest.start

    async def open_callback(self, server, target=None):
        reader, writer = await asyncio.open_connection('127.0.0.1', server.server.sockets[0].getsockname()[1])
        self.addCleanup(writer.close)
        if target is not None:
            writer.write(f'GET {target} HTTP/1.1\r\nHost: local\r\n\r\n'.encode())
            await writer.drain()
        return reader, writer

    async def test_close_cancels_exchange_and_incomplete_request_on_real_connections(self):
        data = await self.start()
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def exchange(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.http.post.side_effect = exchange
        server = CallbackServer(self.oauth, 0)
        await server.start()
        self.addAsyncCleanup(server.close)
        reader, _ = await self.open_callback(server, f'/callback?state={data["state"]}&code=synthetic-code')
        await asyncio.wait_for(entered.wait(), 2)
        incomplete, writer = await self.open_callback(server)
        writer.write(b'GET /callback HTTP/1.1\r\n')
        await writer.drain()
        await asyncio.sleep(0)
        self.assertEqual(2, len(server._handlers))
        await asyncio.wait_for(server.close(), 1)
        self.assertTrue(cancelled.is_set())
        self.assertFalse(server._handlers)
        self.assertEqual(b'', await asyncio.wait_for(reader.read(), 1))
        try:
            remaining = await asyncio.wait_for(incomplete.read(), 1)
        except ConnectionResetError:
            remaining = b''
        self.assertEqual(b'', remaining)
        self.assertEqual('old', self.read()['access_token'])
        self.assertEqual('failed', await self.oauth.status())
        self.assertFalse(await self.oauth.callback(data['state'], 'synthetic-code'))
        self.http.post.assert_awaited_once()

    async def test_success_and_replay_on_real_callback_connections(self):
        data = await self.start()
        server = CallbackServer(self.oauth, 0, return_url='tg://resolve?domain=tendura_bot')
        await server.start()
        self.addAsyncCleanup(server.close)
        target = f'/callback?state={data["state"]}&code=synthetic-code'
        for _ in range(2):
            reader, _ = await self.open_callback(server, target)
            response = await asyncio.wait_for(reader.read(), 2)
            self.assertIn(b'303 See Other', response)
            self.assertIn(b'Location: tg://resolve?domain=tendura_bot\r\n', response)
            self.assertNotIn(b'synthetic-code', response)
            self.assertNotIn(data['state'].encode(), response)
        reader, _ = await self.open_callback(server, '/callback/result')
        response = await asyncio.wait_for(reader.read(), 2)
        self.assertIn(b'303 See Other', response)
        self.assertIn(b'Location: tg://resolve?domain=tendura_bot\r\n', response)
        self.assertNotIn(b'new-secret', response)
        self.assertNotIn('Обработка завершена'.encode(), response)
        self.assertEqual('new-secret', self.read()['access_token'])
        self.http.post.assert_awaited_once()
        await server.close()
        self.assertFalse(server._handlers)

    async def test_close_is_bounded_when_cancellation_cleanup_waits_for_token_lock(self):
        import fcntl
        import os

        data = await self.start()
        entered = asyncio.Event()
        async def exchange(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        self.http.post.side_effect = exchange
        server = CallbackServer(self.oauth, 0)
        await server.start()
        self.addAsyncCleanup(server.close)
        reader, _ = await self.open_callback(server, f'/callback?state={data["state"]}&code=synthetic-code')
        await asyncio.wait_for(entered.wait(), 2)
        fd = os.open(str(self.path) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with patch('tendura.coros.oauth.CALLBACK_CLOSE_TIMEOUT', 0.1):
                await asyncio.wait_for(server.close(), 1)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertFalse(server._handlers)
            self.assertEqual(b'', await asyncio.wait_for(reader.read(), 1))
            self.assertEqual('old', self.read()['access_token'])
            self.assertTrue(self.read()['oauth_session']['used'])
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertFalse(await self.oauth.callback(data['state'], 'synthetic-code'))
        self.http.post.assert_awaited_once()

    async def test_slow_streaming_exchange_obeys_total_and_session_deadlines(self):
        for session_limited in (False, True):
            with self.subTest(session_limited=session_limited):
                self.oauth.clock = time.time
                self.oauth.http = None
                with patch('tendura.coros.oauth.SESSION_SECONDS', 0.25 if session_limited else 600):
                    data = await self.start()
                entered, finished = asyncio.Event(), asyncio.Event()
                chunks = []
                async def token_endpoint(reader, writer):
                    try:
                        await reader.readuntil(b'\r\n\r\n')
                        writer.write(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n')
                        entered.set()
                        while True:
                            writer.write(b'1\r\n \r\n')
                            await writer.drain()
                            chunks.append(True)
                            await asyncio.sleep(0.02)
                    except (ConnectionError, OSError):
                        pass
                    finally:
                        writer.close()
                        finished.set()
                endpoint = await asyncio.start_server(token_endpoint, '127.0.0.1', 0)
                server = CallbackServer(self.oauth, 0)
                await server.start()
                try:
                    url = f'http://127.0.0.1:{endpoint.sockets[0].getsockname()[1]}/token'
                    with patch('tendura.coros.oauth.TOKEN_URL', url), patch(
                            'tendura.coros.oauth.OAUTH_EXCHANGE_TIMEOUT', 90 if session_limited else 0.25):
                        reader, _ = await self.open_callback(server, f'/callback?state={data["state"]}&code=synthetic-code')
                        await asyncio.wait_for(entered.wait(), 2)
                        response = await asyncio.wait_for(reader.read(), 2)
                    self.assertIn(b'303 See Other', response)
                    self.assertNotIn(b'synthetic-code', response)
                    self.assertGreater(len(chunks), 1)
                    self.assertEqual('expired' if session_limited else 'failed', await self.oauth.status())
                    self.assertEqual('old', self.read()['access_token'])
                    self.assertFalse(await self.oauth.callback(data['state'], 'synthetic-code'))
                    await asyncio.wait_for(finished.wait(), 2)
                finally:
                    await server.close()
                    endpoint.close()
                    await endpoint.wait_closed()


class CallbackConfigTest(unittest.TestCase):
    def test_requires_exact_https_uri_and_port(self):
        for uri in ('http://example.org/cb', 'https://example.org/cb?x=1', 'https://user@example.org/cb', 'https://example.org/', 'https://example.org/cb#x'):
            with self.subTest(uri=uri), self.assertRaises(ConfigurationError):
                Settings.from_environ({'TENDURA_COROS_REDIRECT_URI': uri, 'TENDURA_COROS_CALLBACK_PORT': '8080'}).validate_coros_callback()
        Settings.from_environ({'TENDURA_COROS_REDIRECT_URI': 'https://example.org/cb', 'TENDURA_COROS_CALLBACK_PORT': '8080'}).validate_coros_callback()


class OAuthResultTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = OAuthTest.asyncSetUp
    read = OAuthTest.read
    start = OAuthTest.start
    async def test_status_requires_directory_sync_after_callback_replace(self):
        from tendura.telegram.bot import _coros_status
        data = await self.start()
        sync = self.oauth.client._sync_directory
        def fail_after_replace():
            if self.read().get('oauth_result') == 'success':
                raise CorosLocalError('sync failed')
            sync()
        message = SimpleNamespace(reply_text=AsyncMock())
        context = SimpleNamespace(application=SimpleNamespace(bot_data={'settings': SimpleNamespace(allowed_telegram_id=42), 'coros_oauth': self.oauth}))
        update = SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_chat=SimpleNamespace(id=42, type='private'), effective_message=message)
        with patch.object(self.oauth.client, '_sync_directory', side_effect=fail_after_replace):
            with self.assertRaises(CorosLocalError):
                await self.oauth.callback(data['state'], 'code')
            self.assertEqual('success', self.read()['oauth_result'])
            await _coros_status(update, context)
            self.assertNotIn('успешно', message.reply_text.await_args.args[0])
            with self.assertRaises(CorosLocalError):
                await self.oauth.status()
        self.assertEqual('success', await self.oauth.status())

    async def test_result_survives_restart_and_stale_failure(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def exchange(*args, **kwargs):
            entered.set()
            await release.wait()
            raise httpx.ReadTimeout('sensitive')
        self.http.post.side_effect = exchange
        old = await self.start()
        task = asyncio.create_task(self.oauth.callback(old['state'], 'secret'))
        await entered.wait()
        self.assertEqual('processing', await self.oauth.status())
        new = await self.start()
        release.set()
        self.assertFalse(await task)
        restarted = CorosOAuth(CorosClient(self.path), self.oauth.redirect_uri, http=self.http, clock=lambda: self.now)
        self.assertEqual('pending', await restarted.status())
        self.http.post.side_effect = httpx.ReadTimeout('sensitive')
        self.assertFalse(await restarted.callback(new['state'], 'secret'))
        self.assertEqual('failed', await self.oauth.status())
        self.assertNotIn('sensitive', self.path.read_text())
        self.assertEqual('old', self.read()['access_token'])

    async def test_private_status_success_expiry_and_cancel(self):
        from tendura.telegram.bot import _coros_status
        message = SimpleNamespace(reply_text=AsyncMock())
        context = SimpleNamespace(application=SimpleNamespace(bot_data={'settings': SimpleNamespace(allowed_telegram_id=42), 'coros_oauth': self.oauth}))
        update = SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_chat=SimpleNamespace(id=42, type='private'), effective_message=message)
        data = await self.start()
        self.assertTrue(await self.oauth.callback(data['state'], 'secret'))
        await _coros_status(update, context)
        self.assertIn('успешно', message.reply_text.await_args.args[0])
        await self.start()
        self.now += 600
        self.assertEqual('expired', await self.oauth.status())
        await self.start()
        await self.oauth.cancel()
        self.assertEqual('cancelled', await self.oauth.status())
        update.effective_chat.type = 'group'
        await _coros_status(update, context)
        self.assertNotIn('отменено', message.reply_text.await_args.args[0])
