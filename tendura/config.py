"""Загрузка конфигурации Tendura из переменных окружения."""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigurationError(ValueError):
    """Конфигурация не позволяет безопасно запустить приложение."""


@dataclass(frozen=True)
class TeOAuthSettings:
    client_id: str
    redirect_uri: str
    callback_port: int
    key: bytes = field(repr=False)
    key_version: int


@dataclass(frozen=True)
class Settings:
    telegram_token: str | None
    telegram_proxy: str | None
    allowed_telegram_id: int | None
    training_endurance_session: str | None
    training_endurance_cookie: str | None
    training_endurance_user_id: str | None
    timezone: ZoneInfo
    notification_time: time
    state_db: Path
    coros_oauth_file: Path
    alice_skill_id: str | None
    allowed_yandex_user_id: str | None
    coros_redirect_uri: str | None = None
    coros_callback_port: int | None = None
    te_oauth: TeOAuthSettings | None = None

    @classmethod
    def from_environ(cls, environ: dict[str, str] | None = None) -> "Settings":
        values = os.environ if environ is None else environ
        return cls(
            telegram_token=_optional(values, "TENDURA_TELEGRAM_TOKEN"),
            telegram_proxy=_optional(values, "TENDURA_TELEGRAM_PROXY"),
            allowed_telegram_id=_optional_int(values, "TENDURA_ALLOWED_TELEGRAM_ID"),
            training_endurance_session=_optional(values, "TENDURA_TRAINING_ENDURANCE_SESSION"),
            training_endurance_cookie=_optional(values, "TENDURA_TRAINING_ENDURANCE_COOKIE"),
            training_endurance_user_id=_optional(values, "TENDURA_TRAINING_ENDURANCE_USER_ID"),
            timezone=_timezone(values.get("TENDURA_TIMEZONE", "Europe/Moscow")),
            notification_time=_time(values.get("TENDURA_NOTIFICATION_TIME", "07:00")),
            state_db=Path(values.get("TENDURA_STATE_DB", "data/tendura.sqlite3")),
            coros_oauth_file=Path(
                values.get("TENDURA_COROS_OAUTH_FILE", "data/coros-oauth.json")
            ),
            alice_skill_id=_optional(values, "TENDURA_ALICE_SKILL_ID"),
            allowed_yandex_user_id=_optional(
                values, "TENDURA_ALLOWED_YANDEX_USER_ID"
            ),
            coros_redirect_uri=_optional(values, "TENDURA_COROS_REDIRECT_URI"),
            coros_callback_port=_optional_int(values, "TENDURA_COROS_CALLBACK_PORT"),
            te_oauth=_te_oauth_settings(values),
        )

    def validate_runtime(self) -> None:
        self.validate_coros_callback()
        required = [
            ("TENDURA_TELEGRAM_TOKEN", self.telegram_token),
            ("TENDURA_ALLOWED_TELEGRAM_ID", self.allowed_telegram_id),
        ]
        if self.te_oauth is None:
            required.append(
                ("TENDURA_TRAINING_ENDURANCE_USER_ID", self.training_endurance_user_id)
            )
        missing = [name for name, value in required if value is None]
        if missing:
            raise ConfigurationError("Не заданы переменные: " + ", ".join(missing))
        if (
            self.te_oauth is None
            and not self.training_endurance_session
            and not self.training_endurance_cookie
        ):
            raise ConfigurationError(
                "Нужен TENDURA_TRAINING_ENDURANCE_SESSION или TENDURA_TRAINING_ENDURANCE_COOKIE"
            )

    def validate_coros_callback(self) -> None:
        if self.coros_redirect_uri is None and self.coros_callback_port is None:
            return
        if not (
            _valid_callback_uri(self.coros_redirect_uri or "")
            and self.coros_callback_port is not None
            and 1 <= self.coros_callback_port <= 65535
        ):
            raise ConfigurationError("Некорректная конфигурация callback COROS")
        if (
            self.te_oauth is not None
            and self.te_oauth.callback_port == self.coros_callback_port
        ):
            raise ConfigurationError(
                "Порты callback COROS и Training Endurance должны различаться"
            )

    def validate_alice(self) -> None:
        missing = [
            name
            for name, value in (
                ("TENDURA_ALICE_SKILL_ID", self.alice_skill_id),
                ("TENDURA_ALLOWED_YANDEX_USER_ID", self.allowed_yandex_user_id),
                ("TENDURA_TRAINING_ENDURANCE_USER_ID", self.training_endurance_user_id),
            )
            if value is None
        ]
        if missing:
            raise ConfigurationError("Не заданы переменные: " + ", ".join(missing))
        if not self.training_endurance_session and not self.training_endurance_cookie:
            raise ConfigurationError(
                "Нужен TENDURA_TRAINING_ENDURANCE_SESSION или TENDURA_TRAINING_ENDURANCE_COOKIE"
            )


def _valid_callback_uri(value: str) -> bool:
    try:
        uri = urlsplit(value)
        return (
            uri.scheme == "https"
            and bool(uri.hostname)
            and uri.username is None
            and uri.password is None
            and uri.port != 0
            and uri.path.startswith("/")
            and uri.path != "/"
            and not uri.path.startswith("//")
            and uri.path.isascii()
            and not any(c in value for c in "?#\\")
            and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
        )
    except ValueError:
        return False


def _te_oauth_settings(
    values: dict[str, str] | os._Environ[str],
) -> TeOAuthSettings | None:
    names = (
        "TENDURA_TE_OAUTH_CLIENT_ID",
        "TENDURA_TE_OAUTH_REDIRECT_URI",
        "TENDURA_TE_OAUTH_CALLBACK_PORT",
        "TENDURA_TE_OAUTH_KEY",
        "TENDURA_TE_OAUTH_KEY_VERSION",
    )
    raw = {name: _optional(values, name) for name in names}
    if all(value is None for value in raw.values()):
        return None
    missing = [name for name in names if raw[name] is None]
    if missing:
        raise ConfigurationError("Не заданы переменные: " + ", ".join(missing))
    client_id = raw["TENDURA_TE_OAUTH_CLIENT_ID"] or ""
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in client_id):
        raise ConfigurationError("Некорректный TENDURA_TE_OAUTH_CLIENT_ID")
    redirect_uri = raw["TENDURA_TE_OAUTH_REDIRECT_URI"] or ""
    if not _valid_callback_uri(redirect_uri):
        raise ConfigurationError("Некорректная конфигурация callback Training Endurance")
    try:
        callback_port = int(raw["TENDURA_TE_OAUTH_CALLBACK_PORT"] or "")
    except ValueError as error:
        raise ConfigurationError(
            "TENDURA_TE_OAUTH_CALLBACK_PORT должен быть целым числом"
        ) from error
    if not 1 <= callback_port <= 65535:
        raise ConfigurationError(
            "TENDURA_TE_OAUTH_CALLBACK_PORT должен быть в диапазоне 1–65535"
        )
    try:
        key = base64.b64decode(raw["TENDURA_TE_OAUTH_KEY"] or "", validate=True)
    except ValueError:
        raise ConfigurationError(
            "TENDURA_TE_OAUTH_KEY должен быть base64 для 32 байт"
        ) from None
    if len(key) != 32:
        raise ConfigurationError(
            "TENDURA_TE_OAUTH_KEY должен быть base64 для 32 байт"
        )
    try:
        key_version = int(raw["TENDURA_TE_OAUTH_KEY_VERSION"] or "")
    except ValueError as error:
        raise ConfigurationError(
            "TENDURA_TE_OAUTH_KEY_VERSION должен быть целым числом"
        ) from error
    if key_version < 1:
        raise ConfigurationError(
            "TENDURA_TE_OAUTH_KEY_VERSION должен быть положительным целым числом"
        )
    return TeOAuthSettings(
        client_id=client_id,
        redirect_uri=redirect_uri,
        callback_port=callback_port,
        key=key,
        key_version=key_version,
    )


def _optional(values: dict[str, str] | os._Environ[str], name: str) -> str | None:
    value = values.get(name, "").strip()
    return value or None


def _optional_int(values: dict[str, str] | os._Environ[str], name: str) -> int | None:
    value = _optional(values, name)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError as error:
        raise ConfigurationError(f"{name} должен быть целым числом") from error


def _timezone(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(value)
    except ZoneInfoNotFoundError as error:
        raise ConfigurationError(f"Неизвестный часовой пояс: {value}") from error


def _time(value: str) -> time:
    try:
        hour, minute = value.split(":", maxsplit=1)
        return time(hour=int(hour), minute=int(minute))
    except (TypeError, ValueError) as error:
        raise ConfigurationError(
            "TENDURA_NOTIFICATION_TIME должен иметь формат ЧЧ:ММ"
        ) from error
