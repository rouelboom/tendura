"""OAuth Training Endurance, подтверждение привязки и обновление доступа."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import math
import secrets
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

import httpx

from tendura.core.profiles import (
    ConnectionNotFoundError,
    Profile,
    ProfileStore,
)
from tendura.training_endurance.client import (
    TrainingEnduranceClient,
    TrainingEnduranceError,
)

ISSUER = "https://oauth.trainingendurance.com"
DISCOVERY_URL = f"{ISSUER}/.well-known/openid-configuration"
PROVIDER = "training_endurance"
SCOPES = (
    "offline_access",
    "profile:read",
    "training:read",
    "training:write",
)
REQUIRED_SCOPES = frozenset(SCOPES)
STATE_TTL = 600
CONFIRMATION_TTL = 600
EXPIRY_LEEWAY = 60
REQUEST_TIMEOUT = 20
RESULT_MESSAGE = (
    "Обработка завершена. Вернитесь в личный чат Telegram и подтвердите привязку."
)


class TrainingEnduranceOAuthError(RuntimeError):
    """Ошибка OAuth Training Endurance."""


class TrainingEnduranceOAuthTemporaryError(TrainingEnduranceOAuthError):
    """Временная ошибка сети или сервиса Training Endurance."""


class TrainingEnduranceOAuthRevokedError(TrainingEnduranceOAuthError):
    """Доступ Training Endurance отозван и требует повторного входа."""


class TrainingEnduranceOAuthScopeError(TrainingEnduranceOAuthError):
    """Выданы неполные права Training Endurance."""


class TrainingEnduranceOAuthConnectionChangedError(TrainingEnduranceOAuthError):
    """Подключение изменилось во время фоновой операции."""


class TrainingEnduranceOAuthNotConnectedError(TrainingEnduranceOAuthError):
    """У профиля нет подключения Training Endurance."""


@dataclass(frozen=True)
class TrainingEnduranceOAuthStatus:
    state: str
    error: str | None = None
    connection_version: int | None = None


@dataclass(frozen=True)
class TrainingEnduranceAccess:
    profile_id: int
    version: int
    external_id: str
    access_token: str = field(repr=False)


@dataclass(frozen=True)
class _Tokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float
    scopes: tuple[str, ...]


@dataclass
class _Attempt:
    profile_id: int
    chat_id: int
    state: str
    confirm_token: str
    verifier: str = field(repr=False)
    token_endpoint: str = field(repr=False)
    expires_at: float
    stage: str = "pending"
    access_token: str | None = field(default=None, repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    token_expires_at: float | None = None
    external_id: str | None = None
    scopes: tuple[str, ...] = ()


class TrainingEnduranceOAuth:
    result_message = RESULT_MESSAGE

    def __init__(
        self,
        store: ProfileStore,
        *,
        client_id: str,
        redirect_uri: str,
        http: httpx.AsyncClient | None = None,
        clock=time.time,
        owner_telegram_id: int | None = None,
        owner_external_id: str | None = None,
    ) -> None:
        self._store = store
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self._http = http
        self._clock = clock
        self._owner_telegram_id = owner_telegram_id
        self._owner_external_id = owner_external_id
        self._endpoints: tuple[str, str] | None = None
        self._current: dict[int, _Attempt] = {}
        self._states: dict[str, _Attempt] = {}
        self._outcomes: dict[int, tuple[str, str | None]] = {}
        self._start_generation: dict[int, int] = {}
        self._refresh_locks: dict[int, asyncio.Lock] = {}

    async def start(self, profile_id: int, chat_id: int) -> str:
        profile = self._active_profile(profile_id)
        if chat_id != profile.telegram_id:
            raise TrainingEnduranceOAuthError(
                "Вход Training Endurance доступен только в личном чате профиля"
            )
        self._cancel_current(profile_id)
        self._outcomes.pop(profile_id, None)
        generation = self._start_generation.get(profile_id, 0) + 1
        self._start_generation[profile_id] = generation
        try:
            authorization_endpoint, token_endpoint = await self._discover()
        except TrainingEnduranceOAuthError as error:
            if self._start_generation.get(profile_id) == generation:
                self._outcomes[profile_id] = ("failed", str(error))
            raise
        if self._start_generation.get(profile_id) != generation:
            raise TrainingEnduranceOAuthError(
                "Новая попытка входа отменила предыдущую"
            )
        try:
            self._active_profile(profile_id)
        except TrainingEnduranceOAuthError as error:
            self._outcomes[profile_id] = ("failed", str(error))
            raise
        verifier = secrets.token_urlsafe(48)
        state = secrets.token_urlsafe(32)
        attempt = _Attempt(
            profile_id=profile_id,
            chat_id=chat_id,
            state=state,
            confirm_token=secrets.token_urlsafe(32),
            verifier=verifier,
            token_endpoint=token_endpoint,
            expires_at=self._clock() + STATE_TTL,
        )
        self._current[profile_id] = attempt
        self._states[state] = attempt
        challenge = (
            base64.urlsafe_b64encode(
                hashlib.sha256(verifier.encode("ascii")).digest()
            )
            .rstrip(b"=")
            .decode("ascii")
        )
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "scope": " ".join(SCOPES),
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "prompt": "consent",
            }
        )
        return authorization_endpoint + "?" + query

    async def callback(self, state: str | None, code: str | None) -> bool:
        if not isinstance(state, str) or not state:
            return False
        attempt = self._states.get(state)
        if attempt is None:
            return False
        if self._clock() >= attempt.expires_at:
            self._discard_state(attempt, "expired", None)
            return False
        if not isinstance(code, str) or not code:
            self._discard_state(attempt, "denied", None)
            return False
        try:
            self._active_profile(attempt.profile_id)
        except TrainingEnduranceOAuthError as error:
            self._discard_state(attempt, "failed", str(error))
            return False
        self._states.pop(state, None)
        attempt.stage = "exchanging"
        try:
            tokens = await self._exchange(attempt, code)
            if not self._still_current(attempt):
                return False
            if self._clock() >= attempt.expires_at:
                self._discard_state(attempt, "expired", None)
                return False
            client = TrainingEnduranceClient(
                bearer_token=tokens.access_token,
                client=self._http,
            )
            external_id = await client.current_user_id()
        except asyncio.CancelledError:
            if self._still_current(attempt):
                self._discard_current(
                    attempt.profile_id,
                    "failed",
                    "Обмен кода Training Endurance отменён",
                )
            raise
        except TrainingEnduranceOAuthError as error:
            if self._still_current(attempt):
                self._discard_current(attempt.profile_id, "failed", str(error))
            return False
        except TrainingEnduranceError as error:
            if self._still_current(attempt):
                self._discard_current(attempt.profile_id, "failed", str(error))
            return False
        if not self._still_current(attempt):
            return False
        if self._clock() >= attempt.expires_at:
            self._discard_current(attempt.profile_id, "expired", None)
            return False
        try:
            profile = self._active_profile(attempt.profile_id)
        except TrainingEnduranceOAuthError as error:
            self._discard_current(attempt.profile_id, "failed", str(error))
            return False
        legacy_error = self._legacy_external_id_error(profile, external_id)
        if legacy_error is not None:
            self._discard_current(attempt.profile_id, "failed", legacy_error)
            return False
        attempt.stage = "awaiting_confirmation"
        attempt.expires_at = self._clock() + CONFIRMATION_TTL
        attempt.access_token = tokens.access_token
        attempt.refresh_token = tokens.refresh_token
        attempt.token_expires_at = tokens.expires_at
        attempt.external_id = external_id
        attempt.scopes = tokens.scopes
        attempt.verifier = ""
        self._outcomes.pop(attempt.profile_id, None)
        return True

    async def cancel(self, profile_id: int) -> None:
        self._start_generation[profile_id] = (
            self._start_generation.get(profile_id, 0) + 1
        )
        attempt = self._current.get(profile_id)
        if attempt is None:
            return
        if self._clock() >= attempt.expires_at:
            self._discard_current(profile_id, "expired", None)
        else:
            self._discard_current(profile_id, "cancelled", None)

    async def pending_confirmation(
        self, profile_id: int, chat_id: int
    ) -> str | None:
        self._expire_current(profile_id)
        attempt = self._current.get(profile_id)
        if attempt is None or attempt.stage != "awaiting_confirmation":
            return None
        if attempt.chat_id != chat_id:
            return None
        profile = self._store.get_profile(profile_id)
        if profile is None or profile.status != "active":
            return None
        return attempt.confirm_token

    async def confirm(self, profile_id: int, chat_id: int, token: str) -> bool:
        self._expire_current(profile_id)
        attempt = self._current.get(profile_id)
        if attempt is None or attempt.stage != "awaiting_confirmation":
            return False
        if (
            not isinstance(token, str)
            or not token.isascii()
            or not secrets.compare_digest(attempt.confirm_token, token)
        ):
            return False
        if chat_id != attempt.chat_id:
            return False
        try:
            self._active_profile(profile_id)
        except TrainingEnduranceOAuthError:
            return False
        try:
            self._store.save_connection(
                profile_id,
                PROVIDER,
                attempt.external_id,
                access_token=attempt.access_token,
                refresh_token=attempt.refresh_token,
                expires_at=attempt.token_expires_at,
                scopes=attempt.scopes,
            )
        except sqlite3.IntegrityError:
            self._discard_current(
                profile_id,
                "failed",
                "Этот аккаунт Training Endurance уже подключён к другому профилю",
            )
            return False
        self._current.pop(profile_id, None)
        self._outcomes.pop(profile_id, None)
        attempt.access_token = None
        attempt.refresh_token = None
        return True

    async def status(self, profile_id: int) -> TrainingEnduranceOAuthStatus:
        self._expire_current(profile_id)
        connection = self._store.load_connection(profile_id, PROVIDER)
        version = connection.version if connection is not None else None
        attempt = self._current.get(profile_id)
        if attempt is not None:
            state = (
                "awaiting_confirmation"
                if attempt.stage == "awaiting_confirmation"
                else "pending"
            )
            return TrainingEnduranceOAuthStatus(
                state=state, connection_version=version
            )
        outcome = self._outcomes.get(profile_id)
        if outcome is not None:
            state, error = outcome
            return TrainingEnduranceOAuthStatus(
                state=state, error=error, connection_version=version
            )
        if connection is not None:
            return TrainingEnduranceOAuthStatus(
                state="connected", connection_version=version
            )
        return TrainingEnduranceOAuthStatus(state="none")

    async def access(
        self,
        profile_id: int,
        *,
        expected_version: int | None = None,
    ) -> TrainingEnduranceAccess:
        lock = self._refresh_locks.setdefault(profile_id, asyncio.Lock())
        async with lock:
            self._active_profile(profile_id)
            connection = self._store.load_connection(profile_id, PROVIDER)
            if connection is None:
                raise TrainingEnduranceOAuthNotConnectedError(
                    "Нет подключения Training Endurance"
                )
            if (
                expected_version is not None
                and connection.version != expected_version
            ):
                raise TrainingEnduranceOAuthConnectionChangedError(
                    "Подключение Training Endurance изменилось"
                )
            if connection.expires_at > self._clock() + EXPIRY_LEEWAY:
                return TrainingEnduranceAccess(
                    profile_id=profile_id,
                    version=connection.version,
                    external_id=connection.external_id,
                    access_token=connection.access_token,
                )
            token_endpoint = (await self._discover())[1]
            self._active_profile(profile_id)
            current = self._store.load_connection(profile_id, PROVIDER)
            if current is None:
                raise TrainingEnduranceOAuthNotConnectedError(
                    "Нет подключения Training Endurance"
                )
            if current.version != connection.version:
                raise TrainingEnduranceOAuthConnectionChangedError(
                    "Подключение Training Endurance изменилось во время обновления"
                )
            connection = current
            try:
                response = await self._post_form(
                    token_endpoint,
                    {
                        "grant_type": "refresh_token",
                        "client_id": self.client_id,
                        "refresh_token": connection.refresh_token,
                    },
                )
            except (httpx.HTTPError, TimeoutError) as error:
                raise TrainingEnduranceOAuthTemporaryError(
                    "Не удалось обновить доступ Training Endurance"
                ) from error
            if not 200 <= response.status_code < 300:
                error_code = None
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                if isinstance(payload, Mapping):
                    error_code = payload.get("error")
                if error_code == "invalid_grant":
                    deleted = self._store.delete_connection(
                        profile_id,
                        PROVIDER,
                        expected_version=connection.version,
                    )
                    if not deleted:
                        raise TrainingEnduranceOAuthConnectionChangedError(
                            "Подключение Training Endurance изменилось во время обновления"
                        )
                    message = (
                        "Доступ Training Endurance отозван. Подключите аккаунт заново."
                    )
                    self._outcomes[profile_id] = ("revoked", message)
                    raise TrainingEnduranceOAuthRevokedError(message)
                if response.status_code >= 500 or response.status_code == 429:
                    raise TrainingEnduranceOAuthTemporaryError(
                        "Training Endurance временно недоступен"
                    )
                raise TrainingEnduranceOAuthError(
                    "Training Endurance отклонил обновление доступа"
                )
            try:
                body = response.json()
            except ValueError as error:
                raise TrainingEnduranceOAuthError(
                    "Training Endurance вернул некорректный ответ"
                ) from error
            tokens = _parse_tokens(
                body,
                require_refresh=False,
                previous_scopes=connection.scopes,
                previous_refresh_token=connection.refresh_token,
                now=self._clock(),
            )
            try:
                rotated = self._store.rotate_connection_tokens(
                    profile_id,
                    PROVIDER,
                    connection.external_id,
                    access_token=tokens.access_token,
                    refresh_token=tokens.refresh_token,
                    expires_at=tokens.expires_at,
                    expected_version=connection.version,
                )
            except (ConnectionNotFoundError, ValueError) as error:
                raise TrainingEnduranceOAuthConnectionChangedError(
                    "Подключение Training Endurance изменилось во время обновления"
                ) from error
            self._active_profile(profile_id)
            return TrainingEnduranceAccess(
                profile_id=profile_id,
                version=rotated.version,
                external_id=rotated.external_id,
                access_token=rotated.access_token,
            )

    async def disconnect(
        self,
        profile_id: int,
        *,
        expected_version: int | None = None,
    ) -> bool:
        deleted = self._store.delete_connection(
            profile_id, PROVIDER, expected_version=expected_version
        )
        if deleted or expected_version is None:
            self._start_generation[profile_id] = (
                self._start_generation.get(profile_id, 0) + 1
            )
            attempt = self._current.pop(profile_id, None)
            if attempt is not None:
                self._states.pop(attempt.state, None)
                attempt.access_token = None
                attempt.refresh_token = None
            self._outcomes.pop(profile_id, None)
        return deleted

    def _active_profile(self, profile_id: int) -> Profile:
        profile = self._store.get_profile(profile_id)
        if profile is None or profile.status != "active":
            raise TrainingEnduranceOAuthError(
                "Профиль недоступен для Training Endurance"
            )
        return profile

    def _legacy_external_id_error(
        self, profile: Profile, external_id: str
    ) -> str | None:
        expected = self._owner_external_id
        if expected is None:
            return None
        if profile.telegram_id == self._owner_telegram_id:
            if external_id != expected:
                return (
                    "Аккаунт Training Endurance не совпадает с прежним аккаунтом "
                    "владельца. Подключение не изменено."
                )
            return None
        if external_id == expected:
            return (
                "Аккаунт Training Endurance владельца нельзя подключить "
                "к другому профилю."
            )
        return None

    def _still_current(self, attempt: _Attempt) -> bool:
        return self._current.get(attempt.profile_id) is attempt

    def _cancel_current(self, profile_id: int) -> None:
        attempt = self._current.pop(profile_id, None)
        if attempt is not None:
            self._states.pop(attempt.state, None)
            attempt.access_token = None
            attempt.refresh_token = None

    def _discard_current(
        self,
        profile_id: int,
        state: str,
        error: str | None,
    ) -> None:
        self._cancel_current(profile_id)
        self._outcomes[profile_id] = (state, error)

    def _discard_state(
        self,
        attempt: _Attempt,
        state: str,
        error: str | None,
    ) -> None:
        if self._still_current(attempt):
            self._discard_current(attempt.profile_id, state, error)
        else:
            self._states.pop(attempt.state, None)

    def _expire_current(self, profile_id: int) -> None:
        attempt = self._current.get(profile_id)
        if attempt is not None and self._clock() >= attempt.expires_at:
            self._discard_current(profile_id, "expired", None)

    async def _discover(self) -> tuple[str, str]:
        if self._endpoints is not None:
            return self._endpoints
        try:
            response = await self._get(DISCOVERY_URL)
        except (httpx.HTTPError, TimeoutError) as error:
            raise TrainingEnduranceOAuthTemporaryError(
                "Не удалось получить конфигурацию OAuth Training Endurance"
            ) from error
        if not 200 <= response.status_code < 300:
            raise TrainingEnduranceOAuthError(
                "Training Endurance не вернул конфигурацию OAuth"
            )
        try:
            body = response.json()
        except ValueError as error:
            raise TrainingEnduranceOAuthError(
                "Training Endurance вернул некорректную конфигурацию OAuth"
            ) from error
        if not isinstance(body, Mapping):
            raise TrainingEnduranceOAuthError(
                "Training Endurance вернул некорректную конфигурацию OAuth"
            )
        endpoints = (
            _validated_endpoint(body.get("authorization_endpoint")),
            _validated_endpoint(body.get("token_endpoint")),
        )
        self._endpoints = endpoints
        return endpoints

    async def _exchange(self, attempt: _Attempt, code: str) -> _Tokens:
        try:
            response = await self._post_form(
                attempt.token_endpoint,
                {
                    "grant_type": "authorization_code",
                    "client_id": self.client_id,
                    "code": code,
                    "code_verifier": attempt.verifier,
                    "redirect_uri": self.redirect_uri,
                },
            )
        except (httpx.HTTPError, TimeoutError) as error:
            raise TrainingEnduranceOAuthTemporaryError(
                "Не удалось связаться с Training Endurance"
            ) from error
        if not 200 <= response.status_code < 300:
            if response.status_code >= 500 or response.status_code == 429:
                raise TrainingEnduranceOAuthTemporaryError(
                    "Training Endurance временно недоступен"
                )
            raise TrainingEnduranceOAuthError(
                "Training Endurance не принял код авторизации"
            )
        try:
            body = response.json()
        except ValueError as error:
            raise TrainingEnduranceOAuthError(
                "Training Endurance вернул некорректный ответ"
            ) from error
        return _parse_tokens(
            body,
            require_refresh=True,
            previous_scopes=None,
            previous_refresh_token=None,
            now=self._clock(),
        )

    async def _get(self, url: str) -> httpx.Response:
        if self._http is not None:
            return await self._http.get(url)
        async with httpx.AsyncClient(
            timeout=REQUEST_TIMEOUT, trust_env=False
        ) as http:
            return await http.get(url)

    async def _post_form(
        self, url: str, form: Mapping[str, str]
    ) -> httpx.Response:
        if self._http is not None:
            return await self._http.post(url, data=dict(form))
        async with httpx.AsyncClient(
            timeout=REQUEST_TIMEOUT, trust_env=False
        ) as http:
            return await http.post(url, data=dict(form))


def _validated_endpoint(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or any(
            c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value
        )
    ):
        raise TrainingEnduranceOAuthError(
            "Некорректный адрес OAuth Training Endurance"
        )
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as error:
        raise TrainingEnduranceOAuthError(
            "Некорректный адрес OAuth Training Endurance"
        ) from error
    if (
        parsed.scheme != "https"
        or parsed.hostname != "oauth.trainingendurance.com"
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/")
    ):
        raise TrainingEnduranceOAuthError(
            "Некорректный адрес OAuth Training Endurance"
        )
    return value


def _parse_tokens(
    body: object,
    *,
    require_refresh: bool,
    previous_scopes: tuple[str, ...] | None,
    previous_refresh_token: str | None,
    now: float,
) -> _Tokens:
    if not isinstance(body, Mapping):
        raise TrainingEnduranceOAuthError(
            "Training Endurance вернул некорректный ответ"
        )
    token_type = body.get("token_type")
    if token_type is not None and (
        not isinstance(token_type, str) or token_type.lower() != "bearer"
    ):
        raise TrainingEnduranceOAuthError(
            "Training Endurance вернул неподдерживаемый тип токена"
        )
    access_token = body.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise TrainingEnduranceOAuthError(
            "Training Endurance не вернул access token"
        )
    raw_refresh = body.get("refresh_token")
    if require_refresh:
        if not isinstance(raw_refresh, str) or not raw_refresh:
            raise TrainingEnduranceOAuthError(
                "Training Endurance не вернул refresh token"
            )
        refresh_token = raw_refresh
    elif raw_refresh is None:
        if not previous_refresh_token:
            raise TrainingEnduranceOAuthError(
                "Training Endurance не вернул refresh token"
            )
        refresh_token = previous_refresh_token
    elif not isinstance(raw_refresh, str) or not raw_refresh:
        raise TrainingEnduranceOAuthError(
            "Training Endurance вернул некорректный refresh token"
        )
    else:
        refresh_token = raw_refresh
    lifetime = body.get("expires_in")
    if (
        isinstance(lifetime, bool)
        or not isinstance(lifetime, (int, float))
        or not math.isfinite(lifetime)
        or lifetime <= 0
    ):
        raise TrainingEnduranceOAuthError(
            "Training Endurance вернул некорректный срок действия токена"
        )
    scope_value = body.get("scope")
    if scope_value is None:
        if require_refresh:
            raise TrainingEnduranceOAuthScopeError(
                "Training Endurance не вернул список выданных прав"
            )
        scopes = tuple(previous_scopes or ())
    else:
        if not isinstance(scope_value, str) or not scope_value.strip():
            raise TrainingEnduranceOAuthScopeError(
                "Training Endurance вернул некорректный список прав"
            )
        scopes = tuple(scope_value.split())
    missing = REQUIRED_SCOPES - frozenset(scopes)
    if missing:
        raise TrainingEnduranceOAuthScopeError(
            "Training Endurance выдал неполные права: отсутствуют "
            + ", ".join(sorted(missing))
        )
    return _Tokens(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=now + float(lifetime),
        scopes=scopes,
    )
