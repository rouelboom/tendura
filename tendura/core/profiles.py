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

SCHEMA_VERSION = 5
_KEY_SIZE = 32
_NONCE_SIZE = 12
_INVITATION_KINDS = ("single", "shared")

_CONNECTION_VERSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS connection_versions (
    profile_id INTEGER NOT NULL REFERENCES profiles(id),
    provider TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    PRIMARY KEY (profile_id, provider)
)
"""

_INVITATION_HASHES_SCHEMA = """
CREATE TABLE IF NOT EXISTS invitation_hashes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    claimed_by INTEGER,
    claimed_at REAL,
    revoked_at REAL,
    kind TEXT NOT NULL DEFAULT 'single'
        CHECK (kind IN ('single', 'shared'))
)
"""

_INVITATION_CLAIMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS invitation_claims (
    invitation_id INTEGER NOT NULL REFERENCES invitation_hashes(id),
    telegram_id INTEGER NOT NULL,
    claimed_at REAL NOT NULL,
    PRIMARY KEY (invitation_id, telegram_id)
)
"""

_INVITATION_CLAIMS_INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS invitation_claims_telegram_id
ON invitation_claims (telegram_id)
"""

_OWNER_PROFILE_MIGRATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_profile_migrations (
    telegram_id INTEGER PRIMARY KEY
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
            CHECK (notifications_enabled IN (0, 1)),
        deleted_at REAL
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
    _INVITATION_HASHES_SCHEMA,
    _INVITATION_CLAIMS_SCHEMA,
    _INVITATION_CLAIMS_INDEX_SCHEMA,
    _OWNER_PROFILE_MIGRATIONS_SCHEMA,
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
    deleted_at: float | None = None


@dataclass(frozen=True)
class Invitation:
    id: int
    token_hash: str = field(repr=False)
    created_at: float
    expires_at: float
    claimed_by: int | None
    claimed_at: float | None
    revoked_at: float | None
    kind: str = "single"
    claimed_count: int = 0


@dataclass(frozen=True)
class InvitationClaim:
    outcome: str
    profile: Profile | None
    invitation_id: int | None = None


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

    def ensure_owner_profile(
        self,
        telegram_id: int,
        *,
        timezone: str,
        notification_time: time,
        notifications_enabled: bool,
    ) -> tuple[Profile | None, bool]:
        with self._connection() as connection, _transaction(connection):
            migrated = connection.execute(
                "SELECT 1 FROM owner_profile_migrations WHERE telegram_id = ?",
                (telegram_id,),
            ).fetchone()
            if migrated is not None:
                return (
                    _get_profile(connection, "telegram_id = ?", (telegram_id,)),
                    False,
                )
            profile = _get_profile(connection, "telegram_id = ?", (telegram_id,))
            if profile is None:
                cursor = connection.execute(
                    "INSERT INTO profiles "
                    "(telegram_id, status, timezone, notification_time, "
                    "notifications_enabled) VALUES (?, 'active', ?, ?, ?)",
                    (
                        telegram_id,
                        timezone,
                        notification_time.isoformat(),
                        int(notifications_enabled),
                    ),
                )
                profile = Profile(
                    id=cursor.lastrowid,
                    telegram_id=telegram_id,
                    status="active",
                    timezone=timezone,
                    notification_time=notification_time,
                    notifications_enabled=notifications_enabled,
                )
            return profile, True

    def finish_owner_migration(self, telegram_id: int) -> None:
        with self._connection() as connection, _transaction(connection):
            connection.execute(
                "INSERT OR IGNORE INTO owner_profile_migrations (telegram_id) "
                "VALUES (?)",
                (telegram_id,),
            )

    def get_profile(self, profile_id: int) -> Profile | None:
        with self._connection() as connection:
            return _get_profile(connection, "id = ?", (profile_id,))

    def get_profile_by_telegram_id(self, telegram_id: int) -> Profile | None:
        with self._connection() as connection:
            return _get_profile(connection, "telegram_id = ?", (telegram_id,))

    def list_profiles(self) -> list[Profile]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT id, telegram_id, status, timezone, notification_time, "
                "notifications_enabled, deleted_at FROM profiles ORDER BY id"
            ).fetchall()
        return [profile for row in rows if (profile := _profile_from_row(row))]

    def update_profile_settings(
        self,
        profile_id: int,
        *,
        timezone: str,
        notification_time: time,
        notifications_enabled: bool,
    ) -> Profile | None:
        with self._connection() as connection, _transaction(connection):
            cursor = connection.execute(
                "UPDATE profiles SET timezone = ?, notification_time = ?, "
                "notifications_enabled = ? WHERE id = ?",
                (
                    timezone,
                    notification_time.isoformat(),
                    int(notifications_enabled),
                    profile_id,
                ),
            )
            if cursor.rowcount == 0:
                return None
            return _get_profile(connection, "id = ?", (profile_id,))

    def set_profile_status(self, profile_id: int, status: str) -> Profile | None:
        with self._connection() as connection, _transaction(connection):
            cursor = connection.execute(
                "UPDATE profiles SET status = ? WHERE id = ?",
                (status, profile_id),
            )
            if cursor.rowcount == 0:
                return None
            return _get_profile(connection, "id = ?", (profile_id,))

    def delete_profile_data(self, profile_id: int, *, deleted_at: float) -> bool:
        with self._connection() as connection, _transaction(connection):
            cursor = connection.execute(
                "UPDATE profiles SET status = 'deleted', deleted_at = ? "
                "WHERE id = ? AND status != 'deleted'",
                (deleted_at, profile_id),
            )
            if cursor.rowcount == 0:
                return False
            connection.execute(
                "DELETE FROM connections WHERE profile_id = ?", (profile_id,)
            )
            _delete_notification_deliveries(connection, (profile_id,))
            return True

    def purge_deleted_profiles(self, before: float) -> int:
        with self._connection() as connection, _transaction(connection):
            stale_telegram_ids = [
                row[0]
                for row in connection.execute(
                    "SELECT telegram_id FROM profiles "
                    "WHERE status = 'deleted' AND deleted_at IS NOT NULL "
                    "AND deleted_at <= ?",
                    (before,),
                ).fetchall()
            ]
            stale_profiles = connection.execute(
                "SELECT id FROM profiles "
                "WHERE status = 'deleted' AND deleted_at IS NOT NULL "
                "AND deleted_at <= ?",
                (before,),
            ).fetchall()
            if not stale_profiles:
                return 0
            placeholders = ",".join("?" for _ in stale_profiles)
            ids = tuple(row[0] for row in stale_profiles)
            connection.execute(
                f"DELETE FROM connections WHERE profile_id IN ({placeholders})",
                ids,
            )
            connection.execute(
                f"DELETE FROM connection_versions WHERE profile_id IN ({placeholders})",
                ids,
            )
            _delete_notification_deliveries(connection, ids)
            connection.execute(
                f"DELETE FROM profiles WHERE id IN ({placeholders})", ids
            )
            if stale_telegram_ids:
                tg_placeholders = ",".join("?" for _ in stale_telegram_ids)
                stale_ids = tuple(stale_telegram_ids)
                connection.execute(
                    f"DELETE FROM invitation_claims "
                    f"WHERE telegram_id IN ({tg_placeholders})",
                    stale_ids,
                )
                connection.execute(
                    f"DELETE FROM invitation_hashes "
                    f"WHERE kind = 'single' AND claimed_by IN ({tg_placeholders})",
                    stale_ids,
                )
            return len(stale_profiles)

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
        token_hash = _hash_token(token)
        with self._connection() as connection, _transaction(connection):
            connection.execute(
                "INSERT INTO invitation_hashes "
                "(token_hash, created_at, expires_at, claimed_by, claimed_at, revoked_at) "
                "VALUES (?, 0, 0, NULL, NULL, 0)",
                (token_hash,),
            )
        return token_hash

    def create_invitation(
        self,
        token: str,
        *,
        created_at: float,
        expires_at: float,
        kind: str = "single",
    ) -> Invitation:
        if kind not in _INVITATION_KINDS:
            raise ValueError("Неизвестный тип приглашения")
        token_hash = _hash_token(token)
        with self._connection() as connection, _transaction(connection):
            cursor = connection.execute(
                "INSERT INTO invitation_hashes "
                "(token_hash, created_at, expires_at, claimed_by, claimed_at, "
                "revoked_at, kind) "
                "VALUES (?, ?, ?, NULL, NULL, NULL, ?)",
                (token_hash, created_at, expires_at, kind),
            )
            invitation_id = cursor.lastrowid
        return Invitation(
            id=invitation_id,
            token_hash=token_hash,
            created_at=created_at,
            expires_at=expires_at,
            claimed_by=None,
            claimed_at=None,
            revoked_at=None,
            kind=kind,
            claimed_count=0,
        )

    def revoke_invitation(self, invitation_id: int, *, now: float) -> bool:
        with self._connection() as connection, _transaction(connection):
            cursor = connection.execute(
                "UPDATE invitation_hashes SET revoked_at = ? "
                "WHERE id = ? AND revoked_at IS NULL "
                "AND (kind = 'shared' OR claimed_by IS NULL)",
                (now, invitation_id),
            )
            return cursor.rowcount > 0

    def list_invitations(self) -> list[Invitation]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT h.id, h.token_hash, h.created_at, h.expires_at, "
                "h.claimed_by, h.claimed_at, h.revoked_at, h.kind, "
                "(SELECT COUNT(*) FROM invitation_claims c "
                "WHERE c.invitation_id = h.id) "
                "FROM invitation_hashes h ORDER BY h.id"
            ).fetchall()
        return [
            Invitation(
                id=row[0],
                token_hash=row[1],
                created_at=row[2],
                expires_at=row[3],
                claimed_by=row[4],
                claimed_at=row[5],
                revoked_at=row[6],
                kind=row[7],
                claimed_count=row[8],
            )
            for row in rows
        ]

    def claim_invitation(
        self,
        token: str,
        telegram_id: int,
        *,
        now: float,
        timezone: str = "Europe/Moscow",
        notification_time: time = time(7, 0),
        notifications_enabled: bool = True,
    ) -> InvitationClaim:
        token_hash = _hash_token(token)
        with self._connection() as connection, _transaction(connection):
            row = connection.execute(
                "SELECT id, expires_at, claimed_by, revoked_at, kind "
                "FROM invitation_hashes WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row is None:
                return InvitationClaim("invalid", None)
            invitation_id, expires_at, claimed_by, revoked_at, kind = row
            if revoked_at is not None:
                return InvitationClaim("revoked", None, invitation_id)
            if kind == "single" and claimed_by is not None:
                if claimed_by != telegram_id:
                    return InvitationClaim("claimed", None, invitation_id)
                profile = _get_profile(
                    connection, "telegram_id = ?", (telegram_id,)
                )
                if profile is None:
                    return InvitationClaim("deleted", None, invitation_id)
                if profile.status == "blocked":
                    return InvitationClaim("blocked", profile, invitation_id)
                if profile.status == "deleted":
                    return InvitationClaim("deleted", profile, invitation_id)
                if profile.status == "active":
                    return InvitationClaim("already_claimed", profile, invitation_id)
                return InvitationClaim("blocked", profile, invitation_id)
            if now >= expires_at:
                return InvitationClaim("expired", None, invitation_id)
            existing = _get_profile(
                connection, "telegram_id = ?", (telegram_id,)
            )
            if existing is not None:
                if existing.status == "blocked":
                    return InvitationClaim("blocked", existing, invitation_id)
                if existing.status == "deleted":
                    return InvitationClaim("deleted", existing, invitation_id)
                return InvitationClaim(
                    "already_registered", existing, invitation_id
                )
            cursor = connection.execute(
                "INSERT INTO profiles "
                "(telegram_id, status, timezone, notification_time, notifications_enabled) "
                "VALUES (?, 'active', ?, ?, ?)",
                (
                    telegram_id,
                    timezone,
                    notification_time.isoformat(),
                    int(notifications_enabled),
                ),
            )
            profile = Profile(
                id=cursor.lastrowid,
                telegram_id=telegram_id,
                status="active",
                timezone=timezone,
                notification_time=notification_time,
                notifications_enabled=notifications_enabled,
            )
            if kind == "single":
                connection.execute(
                    "UPDATE invitation_hashes SET claimed_by = ?, claimed_at = ? "
                    "WHERE id = ?",
                    (telegram_id, now, invitation_id),
                )
            connection.execute(
                "INSERT INTO invitation_claims "
                "(invitation_id, telegram_id, claimed_at) VALUES (?, ?, ?)",
                (invitation_id, telegram_id, now),
            )
            return InvitationClaim("created", profile, invitation_id)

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
        if version is not None and version not in (1, 2, 3, 4):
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
            elif version in (1, 2, 3, 4):
                if version == 1:
                    connection.execute(_CONNECTION_VERSIONS_SCHEMA)
                    connection.execute(
                        "INSERT OR IGNORE INTO connection_versions "
                        "(profile_id, provider, version) "
                        "SELECT profile_id, provider, version FROM connections"
                    )
                if version in (1, 2):
                    _upgrade_to_3(connection)
                if version in (1, 2, 3):
                    connection.execute(_OWNER_PROFILE_MIGRATIONS_SCHEMA)
                _upgrade_to_5(connection)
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


def _upgrade_to_3(connection: sqlite3.Connection) -> None:
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(profiles)")
    }
    if "deleted_at" not in columns:
        connection.execute("ALTER TABLE profiles ADD COLUMN deleted_at REAL")
    invitation_columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(invitation_hashes)")
    }
    if "id" not in invitation_columns:
        connection.execute(
            "ALTER TABLE invitation_hashes RENAME TO invitation_hashes_old"
        )
        connection.execute(_INVITATION_HASHES_SCHEMA)
        connection.execute(
            "INSERT INTO invitation_hashes "
            "(token_hash, created_at, expires_at, claimed_by, claimed_at, revoked_at) "
            "SELECT token_hash, 0, 0, NULL, NULL, 0 FROM invitation_hashes_old"
        )
        connection.execute("DROP TABLE invitation_hashes_old")


def _upgrade_to_5(connection: sqlite3.Connection) -> None:
    invitation_columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(invitation_hashes)")
    }
    if "kind" not in invitation_columns:
        connection.execute(
            "ALTER TABLE invitation_hashes "
            "ADD COLUMN kind TEXT NOT NULL DEFAULT 'single' "
            "CHECK (kind IN ('single', 'shared'))"
        )
    connection.execute(_INVITATION_CLAIMS_SCHEMA)
    connection.execute(_INVITATION_CLAIMS_INDEX_SCHEMA)
    connection.execute(
        "INSERT OR IGNORE INTO invitation_claims "
        "(invitation_id, telegram_id, claimed_at) "
        "SELECT id, claimed_by, COALESCE(claimed_at, created_at) "
        "FROM invitation_hashes WHERE claimed_by IS NOT NULL"
    )


def _delete_notification_deliveries(
    connection: sqlite3.Connection, profile_ids: tuple[int, ...]
) -> None:
    if connection.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type = 'table' AND name = 'notification_deliveries'"
    ).fetchone() is None:
        return
    placeholders = ",".join("?" for _ in profile_ids)
    connection.execute(
        f"DELETE FROM notification_deliveries WHERE profile_id IN ({placeholders})",
        profile_ids,
    )


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _get_profile(
    connection: sqlite3.Connection, where: str, params: tuple
) -> Profile | None:
    row = connection.execute(
        "SELECT id, telegram_id, status, timezone, notification_time, "
        f"notifications_enabled, deleted_at FROM profiles WHERE {where}",
        params,
    ).fetchone()
    return _profile_from_row(row)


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
    (
        profile_id,
        telegram_id,
        status,
        timezone,
        notification_time,
        enabled,
        deleted_at,
    ) = row
    return Profile(
        id=profile_id,
        telegram_id=telegram_id,
        status=status,
        timezone=timezone,
        notification_time=time.fromisoformat(notification_time),
        notifications_enabled=bool(enabled),
        deleted_at=deleted_at,
    )


def _parse_scopes(scopes: str) -> tuple[str, ...]:
    return tuple(scopes.split()) if scopes else ()
