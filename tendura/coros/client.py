"""Минимальный read-only клиент COROS MCP."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import math
import os
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx


MCP_URL = "https://mcpeu.coros.com/mcp"
TOKEN_URL = "https://mcpeu.coros.com/oauth2/token"
PROTOCOL_VERSION = "2025-06-18"
# HTTPX ограничивает каждую сетевую фазу отдельно (20 секунд), а не весь обмен.
COROS_REFRESH_TIMEOUT = 90
COROS_LOCK_TIMEOUT = 30
COROS_REFRESH_ATTEMPTS = 3

_mcp_tokens: ContextVar = ContextVar("coros_mcp_tokens", default=None)


class CorosError(RuntimeError):
    """COROS недоступен или изменил текстовый контракт MCP."""


class CorosLocalError(CorosError):
    """Локальное состояние недоступно или не сохранено."""


class CorosAuthorizationError(CorosError):
    """Требуется новая авторизация."""


class CorosTemporaryError(CorosError):
    """Временная ошибка до отправки запроса."""


class CorosUncertainError(CorosError):
    """Результат обновления неизвестен; повтор небезопасен."""


class CorosResponseError(CorosError):
    """Ответ сервера несовместим с ожидаемым контрактом."""


@dataclass(frozen=True)
class CorosActivity:
    label_id: str
    sport_type: int
    date: date
    title: str
    duration_seconds: int | None = None
    distance_meters: int | None = None
    report: str | None = None
    perceived_effort: str | None = None
    start_timestamp: int | None = None


class CorosClient:
    def __init__(
        self, token_file: Path, *, client: httpx.AsyncClient | None = None, state=None
    ) -> None:
        self._token_file = token_file
        self._client = client
        self._state = state
        self._temp_prefix = ".coros-" + hashlib.sha256(os.fsencode(token_file.name)).hexdigest()[:16] + "-"

    async def latest_activity(self, *, today: date) -> CorosActivity | None:
        return await self._observe_mcp(self._latest_activity(today=today))

    async def activities_on(self, day: date) -> list[CorosActivity]:
        records = await self._observe_mcp(self._activity_records(day, day, limit=20))
        return [activity for activity in activities_from_records(records) if activity.date == day]

    async def activity_detail(self, activity: CorosActivity) -> CorosActivity:
        return await self._observe_mcp(self._activity_detail(activity))

    async def _observe_mcp(self, operation):
        observation = []
        context = _mcp_tokens.set(observation)
        try:
            try:
                result = await operation
            except CorosTemporaryError:
                await self._record_mcp("temporary", observation)
                raise
            await self._record_mcp("healthy", observation)
            return result
        finally:
            _mcp_tokens.reset(context)

    @staticmethod
    def _generation(tokens: Mapping[str, Any]) -> str:
        if tokens.get("generation"):
            return tokens["generation"]
        return "legacy:" + hashlib.sha256(
            (tokens["client_id"] + "\0" + tokens["access_token"] + "\0" + tokens["refresh_token"]).encode()
        ).hexdigest()

    async def _record_mcp(self, category: str, observation: list) -> None:
        if self._state is None or not observation:
            return
        try:
            async with self._lock():
                current = self._load_tokens()
                used = observation[-1]
                if self._generation(used) == self._generation(current):
                    self._state.record_mcp(category, time.time(), self._generation(current))
        except (sqlite3.Error, OSError) as error:
            raise CorosLocalError("Не удалось сохранить локальное состояние COROS") from error

    async def mcp_state(self, state=None):
        async with self._lock():
            current = self._load_tokens()
            # Между плановой проверкой и этим снимком другой процесс мог обновить отказ.
            self._check_refresh_error(current)
            if current.get("temporary_error"):
                return "temporary", current["temporary_error"]["since"]
            generation = self._generation(current)
            try:
                return (state or self._state).mcp_state(generation)
            except (sqlite3.Error, OSError) as error:
                raise CorosLocalError("Не удалось прочитать локальное состояние COROS") from error

    async def _latest_activity(self, *, today: date) -> CorosActivity | None:
        records = await self._activity_records(today - timedelta(days=1), today, limit=1)
        activity = activity_from_records(records)
        return await self._activity_detail(activity) if activity else None

    async def _activity_records(self, start: date, end: date, *, limit: int) -> str:
        return await self._call_tool(
            "querySportRecords",
            {
                "startDate": start.strftime("%Y%m%d"),
                "endDate": end.strftime("%Y%m%d"),
                "sportTypeCodes": [65535],
                "minDistanceKm": None,
                "maxDistanceKm": None,
                "minDurationMinutes": None,
                "maxDurationMinutes": None,
                "maxAveragePace": None,
                "locationKeyword": None,
                "limit": limit,
            },
        )

    async def _activity_detail(self, activity: CorosActivity) -> CorosActivity:
        detail = await self._call_tool(
            "queryActivitySummary",
            {"labelId": activity.label_id, "sportType": activity.sport_type},
        )
        return activity_with_detail(activity, detail)

    async def _call_tool(self, name: str, arguments: Mapping[str, Any]) -> str:
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        if self._client is not None:
            return await self._post_mcp(self._client, payload)
        async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
            return await self._post_mcp(client, payload)

    async def _post_mcp(self, client, payload):
        tokens = self._load_tokens()
        if "generation" not in tokens:
            async with self._lock():
                tokens = self._load_tokens()
                if "generation" not in tokens:
                    tokens.update(generation=uuid.uuid4().hex, expires_at=None,
                                  lifetime=None, migration_done=False)
                    self._save_tokens(tokens)
        observation = _mcp_tokens.get()
        if observation is not None:
            observation.append(tokens)
        try:
            response = await client.post(MCP_URL, json=payload, headers=_headers(tokens))
            if response.status_code == 401:
                tokens = await self._refresh(client, tokens)
                if observation is not None:
                    observation.append(tokens)
                response = await client.post(MCP_URL, json=payload, headers=_headers(tokens))
        except httpx.RequestError:
            raise CorosTemporaryError("COROS недоступен") from None
        if response.status_code == 429 or response.status_code >= 500:
            raise CorosTemporaryError("COROS недоступен")
        try:
            response.raise_for_status()
            body = response.json()
            result = body["result"]
            if result.get("isError"):
                raise CorosError("COROS MCP не выполнил запрос")
            content = result["content"]
            text = content[0]["text"]
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as error:
            raise CorosError("COROS MCP вернул некорректный ответ") from error
        if not isinstance(text, str):
            raise CorosError("COROS MCP не вернул текст")
        return _decode_text(text)

    async def check_authorization(self) -> None:
        if self._client is not None:
            await self._refresh(self._client, None)
        else:
            async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
                await self._refresh(client, None)

    @asynccontextmanager
    async def _lock(self):
        try:
            fd = os.open(str(self._token_file) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            raise CorosLocalError("Не удалось открыть блокировку COROS") from None
        acquired = False
        try:
            deadline = time.monotonic() + COROS_LOCK_TIMEOUT
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise CorosTemporaryError("Блокировка COROS недоступна") from None
                    await asyncio.sleep(0.05)
            # После аварийного завершения могут остаться файлы незаконченной записи.
            try:
                stale = list(self._token_file.parent.glob(self._temp_prefix + "*"))
                for path in stale:
                    path.unlink()
                if stale:
                    self._sync_directory()
            except OSError:
                raise CorosLocalError("Не удалось очистить временные файлы COROS") from None
            yield
        finally:
            if acquired:
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    async def _refresh(
        self, client: httpx.AsyncClient, tokens: dict[str, Any] | None
    ) -> dict[str, Any]:
        async with self._lock():
            # После сбоя replace уже виден, но его запись в каталог могла не закрепиться.
            self._sync_directory()
            current = self._load_tokens()
            if "generation" not in current:
                current.update(generation=uuid.uuid4().hex, expires_at=None,
                               lifetime=None, migration_done=False)
                self._save_tokens(current)
            self._check_refresh_error(current)
            if tokens is not None and (
                tokens.get("access_token") != current["access_token"]
                or (tokens.get("generation") is not None
                    and tokens.get("generation") != current["generation"])
            ):
                return current
            if tokens is None and not self._refresh_due(current):
                return current

            for attempt in range(COROS_REFRESH_ATTEMPTS):
                current["refresh_pending"] = {"id": uuid.uuid4().hex,
                                              "generation": current["generation"]}
                self._save_tokens(current)
                started = time.time()
                try:
                    async with asyncio.timeout(COROS_REFRESH_TIMEOUT):
                        response = await client.post(
                            TOKEN_URL,
                            data={"grant_type": "refresh_token", "client_id": current["client_id"],
                                  "refresh_token": current["refresh_token"], "resource": MCP_URL},
                        )
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    current.pop("refresh_pending")
                    if attempt == COROS_REFRESH_ATTEMPTS - 1 and "temporary_error" not in current:
                        current["temporary_error"] = {"category": "connection", "since": time.time()}
                    self._save_tokens(current)
                    if attempt == COROS_REFRESH_ATTEMPTS - 1:
                        raise CorosTemporaryError("Не удалось соединиться с COROS") from None
                    await asyncio.sleep(0.2 * (attempt + 1))
                    continue
                except (httpx.RequestError, TimeoutError):
                    raise CorosUncertainError("Результат обновления COROS неизвестен") from None
                try:
                    body = response.json()
                except ValueError:
                    body = None
                if not 200 <= response.status_code < 300:
                    if response.status_code == 400 and isinstance(body, dict) and body.get("error") == "invalid_grant":
                        current.pop("refresh_pending")
                        current["refresh_error"] = "invalid_grant"
                        self._save_tokens(current)
                        raise CorosAuthorizationError("Требуется повторная авторизация COROS")
                    if response.status_code == 429 or response.status_code >= 500:
                        raise CorosUncertainError("Результат обновления COROS неизвестен")
                    current["refresh_error"] = "response"
                    # Маркер остаётся: неизвестно, был ли токен заменён.
                    self._save_tokens(current)
                    raise CorosResponseError("COROS отклонил обновление")
                if not isinstance(body, dict) or not all(
                    isinstance(body.get(key), str) and body[key]
                    for key in ("access_token", "refresh_token")
                ):
                    raise CorosUncertainError("COROS вернул неполный ответ обновления")
                lifetime = body.get("expires_in")
                if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or not math.isfinite(lifetime) or lifetime <= 0:
                    lifetime = None
                current.update(access_token=body["access_token"], refresh_token=body["refresh_token"],
                               generation=uuid.uuid4().hex, migration_done=True,
                               lifetime=lifetime, expires_at=started + lifetime if lifetime else None)
                current.pop("refresh_pending")
                current.pop("refresh_error", None)
                current.pop("temporary_error", None)
                self._save_tokens(current)
                return current
            raise AssertionError("unreachable")

    @staticmethod
    def _check_refresh_error(current: Mapping[str, Any]) -> None:
        if current.get("refresh_pending"):
            raise CorosUncertainError("Результат обновления COROS неизвестен")
        if current.get("refresh_error"):
            error_type = CorosAuthorizationError if current["refresh_error"] == "invalid_grant" else CorosResponseError
            raise error_type("Обновление COROS невозможно")

    @staticmethod
    def _refresh_due(tokens: Mapping[str, Any]) -> bool:
        expiry = tokens.get("expires_at")
        lifetime = tokens.get("lifetime")
        if expiry is None:
            return not tokens.get("migration_done", False)
        if (isinstance(expiry, bool) or not isinstance(expiry, (int, float))
                or not math.isfinite(expiry) or isinstance(lifetime, bool)
                or not isinstance(lifetime, (int, float)) or not math.isfinite(lifetime)
                or lifetime <= 0):
            raise CorosLocalError("Некорректный срок авторизации COROS")
        return time.time() >= expiry - min(7 * 86400, lifetime / 4)

    def _load_tokens(self) -> dict[str, Any]:
        try:
            if self._token_file.stat().st_mode & 0o077:
                raise CorosLocalError("Файл COROS должен иметь права 600")
            tokens = json.loads(self._token_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise CorosLocalError("Не найдена безопасная авторизация COROS") from None
        if not isinstance(tokens, dict) or not all(
            isinstance(tokens.get(name), str) and tokens[name]
            for name in ("client_id", "access_token", "refresh_token")
        ):
            raise CorosLocalError("Авторизация COROS неполна")
        return tokens

    def _save_tokens(self, tokens: Mapping[str, Any]) -> None:
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix=self._temp_prefix, dir=self._token_file.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(tokens, file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self._token_file)
            temporary = None
            self._sync_directory()
        except OSError:
            raise CorosLocalError("Не удалось безопасно сохранить доступ COROS") from None
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass

    def _sync_directory(self) -> None:
        try:
            directory = os.open(self._token_file.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError:
            raise CorosLocalError("Не удалось синхронизировать каталог COROS") from None


def activities_from_records(text: str) -> list[CorosActivity]:
    records = re.split(r"(?m)(?=^\d+\.\s)", text)
    return [activity for record in records if (activity := activity_from_records(record))]


def activity_from_records(text: str) -> CorosActivity | None:
    title_and_date = re.search(
        r"^\d+\.\s+(.+?)\s+—\s+(\d{4}-\d{2}-\d{2})$", text, re.MULTILINE
    )
    identity = re.search(r"LabelId:\s*([^|\n]+)\s*\|\s*SportType:\s*(\d+)", text)
    if title_and_date is None and identity is None:
        return None
    if title_and_date is None or identity is None:
        raise CorosError("COROS изменил формат списка активностей")
    duration = re.search(r"Duration:\s*([0-9:]+)", text)
    distance = re.search(r"Distance:\s*([0-9.]+)\s*km", text)
    start = re.search(r"startTimestamp\s*=\s*(\d+)", text)
    return CorosActivity(
        label_id=identity.group(1).strip(),
        sport_type=int(identity.group(2)),
        date=date.fromisoformat(title_and_date.group(2)),
        title=title_and_date.group(1).strip(),
        duration_seconds=_duration(duration.group(1)) if duration else None,
        distance_meters=round(float(distance.group(1)) * 1000) if distance else None,
        start_timestamp=int(start.group(1)) if start else None,
    )


def activity_with_detail(activity: CorosActivity, text: str) -> CorosActivity:
    fields = {
        name.strip(): value.strip()
        for line in text.splitlines()
        if ":" in line
        for name, value in [line.split(":", maxsplit=1)]
    }
    return replace(
        activity,
        report=_optional(fields.get("Workout Note")),
        perceived_effort=_optional(fields.get("Perceived Effort")),
    )


def _headers(tokens: Mapping[str, Any]) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {tokens['access_token']}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }


def _decode_text(text: str) -> str:
    try:
        decoded = json.loads(text)
    except ValueError:
        return text
    return decoded if isinstance(decoded, str) else text


def _duration(value: str) -> int:
    parts = [int(part) for part in value.split(":")]
    if len(parts) == 2:
        parts.insert(0, 0)
    if len(parts) != 3:
        raise CorosError("COROS вернул некорректную длительность")
    hours, minutes, seconds = parts
    return hours * 3600 + minutes * 60 + seconds


def _optional(value: str | None) -> str | None:
    if value is None or value.strip().lower() in {
        "",
        "-",
        "n/a",
        "none",
        "null",
        "not available",
        "not provided",
        "no workout note",
    }:
        return None
    return value.strip()
