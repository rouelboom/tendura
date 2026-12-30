"""Одноразовое переподключение COROS и локальный callback."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import math
import secrets
import time
import uuid
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from tendura.coros.client import CorosClient, MCP_URL, TOKEN_URL

AUTHORIZE_URL = "https://mcpeu.coros.com/oauth2/authorize"
SCOPES = frozenset({"mcp.tools", "offline_access"})
SESSION_SECONDS = 600
OAUTH_EXCHANGE_TIMEOUT = 90
CALLBACK_CLOSE_TIMEOUT = 5
DEFAULT_CALLBACK_RESULT = (
    "Обработка завершена. Вернитесь в личный чат Telegram и отправьте "
    "/coros_status, чтобы узнать результат."
)


class CorosOAuth:
    def __init__(self, client: CorosClient, redirect_uri: str, *, http=None, clock=time.time):
        self.client = client
        self.redirect_uri = redirect_uri
        self.http = http
        self.clock = clock

    async def start(self) -> str:
        async with self.client._lock():
            self.client._sync_directory()
            current = self.client._load_tokens()
            current.setdefault("generation", uuid.uuid4().hex)
            verifier = secrets.token_urlsafe(48)
            state = secrets.token_urlsafe(32)
            current["oauth_result"] = "pending"
            current["oauth_session"] = {
                "id": uuid.uuid4().hex, "state": state, "verifier": verifier,
                "expires": self.clock() + SESSION_SECONDS, "used": False,
            }
            self.client._save_tokens(current)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
            return AUTHORIZE_URL + "?" + urlencode({
                "response_type": "code", "client_id": current["client_id"],
                "redirect_uri": self.redirect_uri, "scope": "mcp.tools offline_access",
                "resource": MCP_URL, "state": state, "code_challenge": challenge,
                "code_challenge_method": "S256",
            })

    async def cancel(self) -> None:
        async with self.client._lock():
            self.client._sync_directory()
            current = self.client._load_tokens()
            if current.pop("oauth_session", None) is not None:
                current["oauth_result"] = "cancelled"
                self.client._save_tokens(current)

    async def status(self) -> str:
        async with self.client._lock():
            self.client._sync_directory()
            current = self.client._load_tokens()
            session = current.get("oauth_session")
            if isinstance(session, dict) and self.clock() >= session.get("expires", 0):
                current.pop("oauth_session")
                current["oauth_result"] = "expired"
                self.client._save_tokens(current)
            return current.get("oauth_result", "none")

    async def _failed(self, session_id: str) -> None:
        async with self.client._lock():
            current = self.client._load_tokens()
            session = current.get("oauth_session")
            if isinstance(session, dict) and session.get("id") == session_id:
                current.pop("oauth_session")
                current["oauth_result"] = "expired" if self.clock() >= session.get("expires", 0) else "failed"
                self.client._save_tokens(current)

    async def callback(self, state: str, code: str | None) -> bool:
        async with self.client._lock():
            self.client._sync_directory()
            current = self.client._load_tokens()
            session = current.get("oauth_session")
            if (not isinstance(session, dict) or session.get("used")
                    or not isinstance(session.get("state"), str)
                    or not state.isascii()
                    or not secrets.compare_digest(session["state"], state)
                    or self.clock() >= session.get("expires", 0)):
                return False
            if not code:
                current.pop("oauth_session")
                current["oauth_result"] = "cancelled"
                self.client._save_tokens(current)
                return False
            session["used"] = True
            current["oauth_result"] = "processing"
            generation = current.get("generation")
            session_id = session["id"]
            verifier = session.pop("verifier")
            client_id = current["client_id"]
            expires = session["expires"]
            self.client._save_tokens(current)

        started = self.clock()
        try:
            async with asyncio.timeout(min(OAUTH_EXCHANGE_TIMEOUT, expires - started)):
                if self.http is None:
                    async with httpx.AsyncClient(timeout=20, trust_env=False) as http:
                        response = await self._exchange(http, code, verifier, client_id)
                else:
                    response = await self._exchange(self.http, code, verifier, client_id)
                body = response.json()
        except asyncio.CancelledError:
            await self._failed(session_id)
            raise
        except (httpx.HTTPError, ValueError, TimeoutError):
            await self._failed(session_id)
            return False
        if not 200 <= response.status_code < 300 or not isinstance(body, dict):
            await self._failed(session_id)
            return False
        if not all(isinstance(body.get(k), str) and body[k] for k in ("access_token", "refresh_token")):
            await self._failed(session_id)
            return False
        scope = body.get("scope")
        if scope is not None and (not isinstance(scope, str) or frozenset(scope.split()) != SCOPES):
            await self._failed(session_id)
            return False
        lifetime = body.get("expires_in")
        if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or not math.isfinite(lifetime) or lifetime <= 0:
            lifetime = None
        async with self.client._lock():
            self.client._sync_directory()
            current = self.client._load_tokens()
            session = current.get("oauth_session")
            if (not isinstance(session, dict) or session.get("id") != session_id
                    or not session.get("used") or self.clock() >= session.get("expires", 0)
                    or current.get("generation") != generation or current["client_id"] != client_id):
                if isinstance(session, dict) and session.get("id") == session_id:
                    current.pop("oauth_session")
                    current["oauth_result"] = "expired" if self.clock() >= session.get("expires", 0) else "failed"
                    self.client._save_tokens(current)
                return False
            current["oauth_result"] = "success"
            current.update(access_token=body["access_token"], refresh_token=body["refresh_token"],
                           generation=uuid.uuid4().hex, migration_done=True, lifetime=lifetime,
                           expires_at=started + lifetime if lifetime else None)
            for key in ("oauth_session", "refresh_pending", "refresh_error", "temporary_error"):
                current.pop(key, None)
            self.client._save_tokens(current)
            return True

    async def _exchange(self, http, code, verifier, client_id):
        return await http.post(TOKEN_URL, data={
            "grant_type": "authorization_code", "client_id": client_id, "code": code,
            "code_verifier": verifier, "redirect_uri": self.redirect_uri, "resource": MCP_URL,
        })


class CallbackServer:
    def __init__(
        self,
        oauth: CorosOAuth,
        port: int,
        *,
        result_message: str | None = None,
        return_url: str | None = None,
    ):
        self.oauth = oauth
        self.port = port
        self.path = urlsplit(oauth.redirect_uri).path
        self.return_url = return_url
        self.result_message = (
            result_message
            if result_message is not None
            else getattr(oauth, "result_message", DEFAULT_CALLBACK_RESULT)
        )
        self.server = None
        self._handlers = {}
        self._closing = False

    async def start(self):
        self._closing = False
        self.server = await asyncio.start_server(self._accept, "127.0.0.1", self.port, limit=8192)

    def _accept(self, reader, writer):
        if self._closing:
            writer.transport.abort()
            return
        task = asyncio.create_task(self._handle(reader, writer))
        self._handlers[task] = writer
        task.add_done_callback(self._handler_done)

    def _handler_done(self, task):
        self._handlers.pop(task, None)
        if not task.cancelled():
            task.exception()

    async def close(self):
        if self.server:
            self._closing = True
            self.server.close()
            deadline = asyncio.get_running_loop().time() + CALLBACK_CLOSE_TIMEOUT
            handlers = list(self._handlers)
            for task in handlers:
                # В Python 3.13 wait_closed ждёт и активные соединения.
                self._handlers[task].transport.abort()
                task.cancel()
            if handlers:
                _, pending = await asyncio.wait(handlers, timeout=CALLBACK_CLOSE_TIMEOUT)
                for task in pending:
                    task.cancel()
            try:
                async with asyncio.timeout_at(deadline):
                    await self.server.wait_closed()
            except TimeoutError:
                pass

    async def _handle(self, reader, writer):
        result_page = False
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            line = request.split(b"\r\n", 1)[0]
            parts = line.decode("ascii").strip().split(" ")
            if len(parts) != 3 or parts[0] != "GET" or parts[2] not in ("HTTP/1.0", "HTTP/1.1"):
                return
            target = urlsplit(parts[1])
            if not target.scheme and not target.netloc and target.path == self.path + "/result" and not target.query:
                result_page = True
                return
            if target.scheme or target.netloc or target.path != self.path:
                return
            params = parse_qs(target.query, keep_blank_values=True, max_num_fields=10)
            states = params.get("state", [])
            codes = params.get("code", [])
            errors = params.get("error", [])
            if len(states) == 1 and len(codes) <= 1 and len(errors) <= 1 and not (codes and errors):
                await self.oauth.callback(states[0], codes[0] if codes else None)
        except Exception:
            # Ошибка обработчика не должна попасть в журнал вместе с запросом.
            pass
        finally:
            if self._closing:
                writer.close()
            else:
                await self._respond(writer, result_page)

    async def _respond(self, writer, result_page):
        try:
            # Ни результат обмена, ни параметры запроса не отражаются в ответе.
            headers = b"Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nContent-Security-Policy: default-src 'none'\r\nX-Content-Type-Options: nosniff\r\nConnection: close\r\n"
            if self.return_url:
                writer.write(b"HTTP/1.1 303 See Other\r\n" + headers + b"Location: " + self.return_url.encode("ascii") + b"\r\nContent-Length: 0\r\n\r\n")
            elif result_page:
                body = self.result_message.encode()
                writer.write(b"HTTP/1.1 200 OK\r\n" + headers + b"Content-Type: text/plain; charset=utf-8\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
            else:
                writer.write(b"HTTP/1.1 303 See Other\r\n" + headers + b"Location: " + (self.path + "/result").encode("ascii") + b"\r\nContent-Length: 0\r\n\r\n")
            async with asyncio.timeout(CALLBACK_CLOSE_TIMEOUT):
                await writer.drain()
        except (ConnectionError, OSError, TimeoutError):
            pass
        finally:
            writer.close()
