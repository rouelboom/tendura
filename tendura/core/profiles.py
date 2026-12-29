"""SQLite-хранилище профилей, подключений и хешей приглашений."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SCHEMA_VERSION = 2
_KEY_SIZE = 32
_NONCE_SIZE = 12

_CONNECTION_VERSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS connection_versions (
    profile_id INTEGER NOT NULL REFERENCES profiles(id),
    provider TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    PRIMARY KEY (profile_id, provider)
)
"""

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS schema_version (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        version INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS profiles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        telegram_id INTEGER NOT NULL UNIQUE,
        status TEXT NOT NULL,
        timezone TEXT NOT NULL,
        notification_time TEXT NOT NULL,
        notifications_enabled INTEGER NOT NULL
            CHECK (notifications_enabled IN (0, 1))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS connections (
        profile_id INTEGER NOT NULL REFERENCES profiles(id),
        provider TEXT NOT NULL,
        external_id TEXT NOT NULL,
        expires_at REAL NOT NULL,
        scopes TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version >= 1),
        nonce BLOB NOT NULL UNIQUE,
        ciphertext BLOB NOT NULL,
        PRIMARY KEY (profile_id, provider),
        UNIQUE (provider, external_id)
    )
    """,
    _CONNECTION_VERSIONS_SCHEMA,
    """
    CREATE TABLE IF NOT EXISTS invitation_hashes (
        token_hash TEXT PRIMARY KEY
    )
    """,
)


class ConnectionDecryptionError(ValueError):
    """Не удалось проверить или расшифровать секреты подключения."""


class ConnectionNotFoundError(LookupError):
    """Подключение профиля для провайдера не найдено."""


@dataclass(frozen=True)
class Profile:
    id: int
    telegram_id: int
    status: str
    timezone: str
    notification_time: time
    notifications_enabled: bool


@dataclass(frozen=True)
class Connection:
    profile_id: int
    provider: str
    external_id: str
    expires_at: float
    scopes: tuple[str, ...]
    version: int
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)


class ProfileStore:
    def __init__(self, path: Path, *, key: bytes, key_version: int) -> None:
        self._path = path
        self._key = _validate_key(key)
        self._key_version = _validate_key_version(key_version)

    def create_profile(
        self,
        telegram_id: int,
        status: str,
        timezone: str,
        notification_time: time,
        notifications_enabled: bool,
    ) -> Profile:
        with self._connection() as connection, _transaction(connection):
            cursor = connection.execute(
                "INSERT INTO profiles "
                "(telegram_id, status, timezone, notification_time, notifications_enabled) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    telegram_id,
                    status,
                    timezone,
                    notification_time.isoformat(),
                    int(notifications_enabled),
                ),
            )
            profile_id = cursor.lastrowid
        return Profile(
            id=profile_id,
            telegram_id=telegram_id,
            status=status,
            timezone=timezone,
            notification_time=notification_time,
            notifications_enabled=notifications_enabled,
        )

    def get_profile(self, profile_id: int) -> Profile | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id, telegram_id, status, timezone, notification_time, "
                "notifications_enabled FROM profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
        return _profile_from_row(row)

    def get_profile_by_telegram_id(self, telegram_id: int) -> Profile | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id, telegram_id, status, timezone, notification_time, "
                "notifications_enabled FROM profiles WHERE telegram_id = ?",
                (telegram_id,),
            ).fetchone()
        return _profile_from_row(row)

    def save_connection(
        self,
        profile_id: int,
        provider: str,
        external_id: str,
        *,
        access_token: str,
        refresh_token: str,
        expires_at: float,
        scopes: tuple[str, ...] = (),
    ) -> Connection:
        scopes = tuple(scopes)
        with self._connection() as connection, _transaction(connection):
            row = connection.execute(
                "SELECT external_id, version, nonce, ciphertext "
                "FROM connections WHERE profile_id = ? AND provider = ?",
                (profile_id, provider),
            ).fetchone()
            counter_row = connection.execute(
                "SELECT version FROM connection_versions "
                "WHERE profile_id = ? AND provider = ?",
                (profile_id, provider),
            ).fetchone()
            last_version = counter_row[0] if counter_row is not None else 0
            if row is None:
                existing = connection.execute(
                    "SELECT profile_id, provider, external_id, nonce, ciphertext "
                    "FROM connections ORDER BY profile_id, provider LIMIT 1"
                ).fetchone()
                if existing is not None:
                    (
                        existing_profile_id,
                        existing_provider,
                        existing_external_id,
                        existing_nonce,
                        existing_ciphertext,
                    ) = existing
                    _decrypt_tokens(
                        self._key,
                        self._key_version,
                        existing_profile_id,
                        existing_provider,
                        existing_external_id,
                        existing_nonce,
                        existing_ciphertext,
                    )
                version = last_version + 1
            else:
                stored_external_id, stored_version, nonce, ciphertext = row
                _decrypt_tokens(
                    self._key,
                    self._key_version,
                    profile_id,
                    provider,
                    stored_external_id,
                    nonce,
                    ciphertext,
                )
                version = max(stored_version, last_version) + 1
            nonce, ciphertext = _encrypt_tokens(
                self._key,
                self._key_version,
                profile_id,
                provider,
                external_id,
                access_token,
                refresh_token,
            )
            if row is None:
                connection.execute(
                    "INSERT INTO connections "
                    "(profile_id, provider, external_id, expires_at, scopes, version, "
                    "nonce, ciphertext) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        profile_id,
                        provider,
                        external_id,
                        expires_at,
                        " ".join(scopes),
                        version,
                        nonce,
                        ciphertext,
                    ),
                )
            else:
                connection.execute(
                    "UPDATE connections SET external_id = ?, expires_at = ?, scopes = ?, "
                    "version = ?, nonce = ?, ciphertext = ? "
                    "WHERE profile_id = ? AND provider = ?",
                    (
                        external_id,
                        expires_at,
                        " ".join(scopes),
                        version,
                        nonce,
                        ciphertext,
                        profile_id,
                        provider,
                    ),
                )
            connection.execute(
                "INSERT INTO connection_versions (profile_id, provider, version) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(profile_id, provider) DO UPDATE SET version = excluded.version",
                (profile_id, provider, version),
            )
        return Connection(
            profile_id=profile_id,
            provider=provider,
            external_id=external_id,
            expires_at=expires_at,
            scopes=scopes,
            version=version,
            access_token=access_token,
            refresh_token=refresh_token,
        )

    def load_connection(self, profile_id: int, provider: str) -> Connection | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT profile_id, provider, external_id, expires_at, scopes, version, "
                "nonce, ciphertext FROM connections "
                "WHERE profile_id = ? AND provider = ?",
                (profile_id, provider),
            ).fetchone()
        if row is None:
            return None
        profile_id, provider, external_id, expires_at, scopes, version, nonce, ciphertext = row
        access_token, refresh_token = _decrypt_tokens(
            self._key,
            self._key_version,
            profile_id,
            provider,
            external_id,
            nonce,
            ciphertext,
        )
        return Connection(
            profile_id=profile_id,
            provider=provider,
            external_id=external_id,
            expires_at=expires_at,
            scopes=_parse_scopes(scopes),
            version=version,
            access_token=access_token,
            refresh_token=refresh_token,
        )

    def rotate_connection_tokens(
        self,
        profile_id: int,
        provider: str,
        external_id: str,
        *,
        access_token: str,
        refresh_token: str,
        expires_at: float,
        expected_version: int | None = None,
    ) -> Connection:
        with self._connection() as connection, _transaction(connection):
            row = connection.execute(
                "SELECT external_id, scopes, version, nonce, ciphertext "
                "FROM connections WHERE profile_id = ? AND provider = ?",
                (profile_id, provider),
            ).fetchone()
            if row is None:
                raise ConnectionNotFoundError(
                    f"Нет подключения {provider} для профиля {profile_id}"
                )
            stored_external_id, scopes, version, nonce, ciphertext = row
            _decrypt_tokens(
                self._key,
                self._key_version,
                profile_id,
                provider,
                stored_external_id,
                nonce,
                ciphertext,
            )
            if stored_external_id != external_id:
                raise ValueError("Внешний ID не совпадает с сохранённой привязкой")
            if expected_version is not None and version != expected_version:
                raise ValueError("Версия подключения устарела")
            nonce, ciphertext = _encrypt_tokens(
                self._key,
                self._key_version,
                profile_id,
                provider,
                stored_external_id,
                access_token,
                refresh_token,
            )
            connection.execute(
                "UPDATE connections SET expires_at = ?, nonce = ?, ciphertext = ? "
                "WHERE profile_id = ? AND provider = ?",
                (expires_at, nonce, ciphertext, profile_id, provider),
            )
        return Connection(
            profile_id=profile_id,
            provider=provider,
            external_id=stored_external_id,
            expires_at=expires_at,
            scopes=_parse_scopes(scopes),
            version=version,
            access_token=access_token,
            refresh_token=refresh_token,
        )

    def delete_connection(
        self,
        profile_id: int,
        provider: str,
        *,
        expected_version: int | None = None,
    ) -> bool:
        with self._connection() as connection, _transaction(connection):
            if expected_version is None:
                cursor = connection.execute(
                    "DELETE FROM connections WHERE profile_id = ? AND provider = ?",
                    (profile_id, provider),
                )
            else:
                cursor = connection.execute(
                    "DELETE FROM connections "
                    "WHERE profile_id = ? AND provider = ? AND version = ?",
                    (profile_id, provider, expected_version),
                )
            return cursor.rowcount > 0

    def change_key(self, new_key: bytes, new_key_version: int) -> None:
        key = _validate_key(new_key)
        key_version = _validate_key_version(new_key_version)
        with self._connection() as connection, _transaction(connection):
            rows = connection.execute(
                "SELECT profile_id, provider, external_id, nonce, ciphertext "
                "FROM connections"
            ).fetchall()
            updates = []
            for profile_id, provider, external_id, nonce, ciphertext in rows:
                access_token, refresh_token = _decrypt_tokens(
                    self._key,
                    self._key_version,
                    profile_id,
                    provider,
                    external_id,
                    nonce,
                    ciphertext,
                )
                new_nonce, new_ciphertext = _encrypt_tokens(
                    key,
                    key_version,
                    profile_id,
                    provider,
                    external_id,
                    access_token,
                    refresh_token,
                )
                updates.append((new_nonce, new_ciphertext, profile_id, provider))
            connection.executemany(
                "UPDATE connections SET nonce = ?, ciphertext = ? "
                "WHERE profile_id = ? AND provider = ?",
                updates,
            )
        self._key = key
        self._key_version = key_version

    def save_invitation_token(self, token: str) -> str:
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._connection() as connection, _transaction(connection):
            connection.execute(
                "INSERT INTO invitation_hashes (token_hash) VALUES (?)",
                (token_hash,),
            )
        return token_hash

    @contextmanager
    def _connection(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self._path, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            self._ensure_schema(connection)
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _ensure_schema(connection: sqlite3.Connection) -> None:
        version = _schema_version(connection)
        if version == SCHEMA_VERSION:
            return
        if version is not None and version != 1:
            raise RuntimeError(f"Неподдерживаемая версия схемы хранилища: {version}")
        connection.execute("BEGIN IMMEDIATE")
        try:
            version = _schema_version(connection)
            if version is None:
                for statement in _SCHEMA:
                    connection.execute(statement)
                connection.execute(
                    "INSERT INTO schema_version (id, version) VALUES (1, ?)",
                    (SCHEMA_VERSION,),
                )
            elif version == 1:
                connection.execute(_CONNECTION_VERSIONS_SCHEMA)
                connection.execute(
                    "INSERT OR IGNORE INTO connection_versions "
                    "(profile_id, provider, version) "
                    "SELECT profile_id, provider, version FROM connections"
                )
                connection.execute(
                    "UPDATE schema_version SET version = ? WHERE id = 1",
                    (SCHEMA_VERSION,),
                )
            elif version != SCHEMA_VERSION:
                raise RuntimeError(
                    f"Неподдерживаемая версия схемы хранилища: {version}"
                )
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise


@contextmanager
def _transaction(connection: sqlite3.Connection):
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def _schema_version(connection: sqlite3.Connection) -> int | None:
    if connection.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone() is None:
        return None
    row = connection.execute(
        "SELECT version FROM schema_version WHERE id = 1"
    ).fetchone()
    return None if row is None else row[0]


def _validate_key(key: bytes) -> bytes:
    if not isinstance(key, (bytes, bytearray)) or len(key) != _KEY_SIZE:
        raise ValueError("Ключ шифрования должен быть 32 байта")
    return bytes(key)


def _validate_key_version(key_version: int) -> int:
    if isinstance(key_version, bool) or not isinstance(key_version, int) or key_version < 1:
        raise ValueError("Версия ключа должна быть положительным целым числом")
    return key_version


def _associated_data(
    profile_id: int,
    provider: str,
    external_id: str,
    key_version: int,
) -> bytes:
    return json.dumps(
        [profile_id, provider, external_id, key_version],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _encrypt_tokens(
    key: bytes,
    key_version: int,
    profile_id: int,
    provider: str,
    external_id: str,
    access_token: str,
    refresh_token: str,
) -> tuple[bytes, bytes]:
    plaintext = json.dumps(
        {"access_token": access_token, "refresh_token": refresh_token},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    nonce = os.urandom(_NONCE_SIZE)
    ciphertext = AESGCM(key).encrypt(
        nonce,
        plaintext,
        _associated_data(profile_id, provider, external_id, key_version),
    )
    return nonce, ciphertext


def _decrypt_tokens(
    key: bytes,
    key_version: int,
    profile_id: int,
    provider: str,
    external_id: str,
    nonce: bytes,
    ciphertext: bytes,
) -> tuple[str, str]:
    try:
        plaintext = AESGCM(key).decrypt(
            nonce,
            ciphertext,
            _associated_data(profile_id, provider, external_id, key_version),
        )
    except InvalidTag as error:
        raise ConnectionDecryptionError("Не удалось расшифровать подключение") from error
    payload = json.loads(plaintext.decode("utf-8"))
    return payload["access_token"], payload["refresh_token"]


def _profile_from_row(row) -> Profile | None:
    if row is None:
        return None
    profile_id, telegram_id, status, timezone, notification_time, enabled = row
    return Profile(
        id=profile_id,
        telegram_id=telegram_id,
        status=status,
        timezone=timezone,
        notification_time=time.fromisoformat(notification_time),
        notifications_enabled=bool(enabled),
    )


def _parse_scopes(scopes: str) -> tuple[str, ...]:
    return tuple(scopes.split()) if scopes else ()
