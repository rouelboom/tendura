"""Загрузка конфигурации Tendura из переменных окружения."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.parse import urlsplit


class ConfigurationError(ValueError):
    """Конфигурация не позволяет безопасно запустить приложение."""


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
        )

    def validate_runtime(self) -> None:
        self.validate_coros_callback()
        missing = [
            name
            for name, value in (
                ("TENDURA_TELEGRAM_TOKEN", self.telegram_token),
                ("TENDURA_ALLOWED_TELEGRAM_ID", self.allowed_telegram_id),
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

    def validate_coros_callback(self) -> None:
        if self.coros_redirect_uri is None and self.coros_callback_port is None:
            return
        try:
            uri = urlsplit(self.coros_redirect_uri or "")
            valid = (uri.scheme == "https" and bool(uri.hostname) and uri.username is None
                     and uri.password is None and uri.port != 0 and uri.path.startswith("/")
                     and uri.path != "/" and not uri.path.startswith("//") and uri.path.isascii()
                     and not any(c in self.coros_redirect_uri for c in "?#\\")
                     and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in self.coros_redirect_uri or "")
                     and self.coros_callback_port is not None
                     and 1 <= self.coros_callback_port <= 65535)
        except ValueError:
            valid = False
        if not valid:
            raise ConfigurationError("Некорректная конфигурация callback COROS")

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
