from __future__ import annotations

import hashlib
import shutil
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, time
from pathlib import Path

from tendura.core.notification_state import NotificationState
from tendura.core.profiles import (
    ConnectionDecryptionError,
    ConnectionNotFoundError,
    Profile,
    ProfileStore,
    SCHEMA_VERSION,
)

KEY = b"0123456789abcdef0123456789abcdef"
NEW_KEY = b"fedcba9876543210fedcba9876543210"
THIRD_KEY = b"abcdefghijklmnopqrstuvwxyz012345"
ACCESS_TOKEN = "synthetic-access-token-profile-store-1"
REFRESH_TOKEN = "synthetic-refresh-token-profile-store-1"
ACCESS_TOKEN_2 = "synthetic-access-token-profile-store-2"
REFRESH_TOKEN_2 = "synthetic-refresh-token-profile-store-2"
ACCESS_TOKEN_3 = "synthetic-access-token-profile-store-3"
REFRESH_TOKEN_3 = "synthetic-refresh-token-profile-store-3"
SCOPES = (
    "profile:read",
    "training:read",
    "training:write",
    "offline_access",
)


class ProfileStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "state.sqlite3"
        self.store = ProfileStore(self.path, key=KEY, key_version=1)

    def create_profile(
        self,
        telegram_id: int = 1001,
        *,
        status: str = "active",
        timezone: str = "Europe/Moscow",
        notification_time: time = time(7, 0),
        notifications_enabled: bool = True,
    ) -> Profile:
        return self.store.create_profile(
            telegram_id,
            status,
            timezone,
            notification_time,
            notifications_enabled,
        )

    def save_connection(
        self,
        profile_id: int,
        provider: str = "training_endurance",
        external_id: str = "te-user-1",
        *,
        access_token: str = ACCESS_TOKEN,
        refresh_token: str = REFRESH_TOKEN,
        expires_at: float = 1000.0,
        scopes: tuple[str, ...] = SCOPES,
    ):
        return self.store.save_connection(
            profile_id,
            provider,
            external_id,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
            scopes=scopes,
        )

    def test_migrates_old_database_copy_atomically_and_repeatably(self) -> None:
        old_path = self.directory / "old.sqlite3"
        state = NotificationState(old_path)
        state.mark_sent(date(2026, 12, 29))
        state.record_mcp("healthy", 100.0, "generation-1")
        state.coros_transition("healthy", 100.0)
        with closing(sqlite3.connect(old_path)) as connection:
            old_tables = connection.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'table' AND name != 'sqlite_sequence' ORDER BY name"
            ).fetchall()
        old_names = {name for name, _ in old_tables}
        self.assertEqual(
            {"daily_notifications", "coros_mcp", "coros_notifications"},
            old_names,
        )

        copy_path = self.directory / "copy.sqlite3"
        shutil.copy2(old_path, copy_path)
        store = ProfileStore(copy_path, key=KEY, key_version=1)
        profile = store.create_profile(
            1001, "active", "Europe/Moscow", time(7, 0), True
        )

        old_copy_tables = [
            row
            for row in _fetchall(
                copy_path,
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'table' AND name != 'sqlite_sequence' ORDER BY name",
            )
            if row[0] in old_names
        ]
        self.assertEqual(old_tables, old_copy_tables)
        self.assertEqual(
            [("2026-12-29",)],
            _fetchall(copy_path, "SELECT day FROM daily_notifications"),
        )
        self.assertEqual(
            [("healthy", 100.0, "generation-1")],
            _fetchall(copy_path, "SELECT category, since, generation FROM coros_mcp"),
        )
        self.assertEqual(
            [("healthy", 100.0)],
            _fetchall(copy_path, "SELECT category, since FROM coros_notifications"),
        )
        self.assertEqual(
            [(1, SCHEMA_VERSION)],
            _fetchall(copy_path, "SELECT id, version FROM schema_version"),
        )

        repeated = ProfileStore(copy_path, key=KEY, key_version=1)
        self.assertEqual(profile, repeated.get_profile(profile.id))
        second = repeated.create_profile(
            1002, "active", "UTC", time(8, 30), False
        )
        self.assertEqual(profile.id + 1, second.id)
        self.assertEqual(
            [(1, SCHEMA_VERSION)],
            _fetchall(copy_path, "SELECT id, version FROM schema_version"),
        )
        old_copy_tables_again = [
            row
            for row in _fetchall(
                copy_path,
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'table' AND name != 'sqlite_sequence' ORDER BY name",
            )
            if row[0] in old_names
        ]
        self.assertEqual(old_tables, old_copy_tables_again)
        self.assertNotIn(
            "profiles",
            {row[0] for row in _fetchall(old_path, "SELECT name FROM sqlite_master")},
        )

    def test_read_does_not_wait_for_concurrent_immediate_transaction(self) -> None:
        profile = self.create_profile()
        connection = self.save_connection(profile.id, "training_endurance", "te-1")
        with closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                self.assertEqual(profile, self.store.get_profile(profile.id))
                self.assertEqual(
                    connection,
                    self.store.load_connection(profile.id, "training_endurance"),
                )
            finally:
                writer.execute("ROLLBACK")

    def test_rejects_unknown_schema_version_without_creating_tables(self) -> None:
        path = self.directory / "future.sqlite3"
        _execute(
            path,
            "CREATE TABLE schema_version (id INTEGER PRIMARY KEY, version INTEGER NOT NULL)",
        )
        _execute(path, "INSERT INTO schema_version (id, version) VALUES (1, 99)")

        with self.assertRaisesRegex(RuntimeError, "99"):
            ProfileStore(path, key=KEY, key_version=1).get_profile(1)

        tables = {
            row[0]
            for row in _fetchall(path, "SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        self.assertEqual({"schema_version"}, tables)
        self.assertEqual([(1, 99)], _fetchall(path, "SELECT id, version FROM schema_version"))

    def test_profile_roundtrip_and_unique_telegram_id(self) -> None:
        profile = self.create_profile()
        second = self.create_profile(
            1002,
            status="blocked",
            timezone="UTC",
            notification_time=time(8, 30),
            notifications_enabled=False,
        )

        self.assertEqual("active", profile.status)
        self.assertEqual("Europe/Moscow", profile.timezone)
        self.assertEqual(time(7, 0), profile.notification_time)
        self.assertTrue(profile.notifications_enabled)
        self.assertEqual(profile, self.store.get_profile(profile.id))
        self.assertEqual(profile, self.store.get_profile_by_telegram_id(1001))
        self.assertEqual(second, self.store.get_profile_by_telegram_id(1002))
        self.assertEqual("blocked", second.status)
        self.assertEqual(time(8, 30), second.notification_time)
        self.assertFalse(second.notifications_enabled)
        self.assertIsNone(self.store.get_profile(999))
        self.assertIsNone(self.store.get_profile_by_telegram_id(999))

        with self.assertRaises(sqlite3.IntegrityError):
            self.create_profile()
        self.assertEqual(
            [(2,)],
            _fetchall(self.path, "SELECT COUNT(*) FROM profiles"),
        )

    def test_connection_uniqueness_and_isolation(self) -> None:
        first = self.create_profile(1001)
        second = self.create_profile(1002)
        first_te = self.save_connection(first.id, "training_endurance", "te-1")
        first_coros = self.save_connection(
            first.id,
            "coros",
            "te-1",
            access_token=ACCESS_TOKEN_2,
            refresh_token=REFRESH_TOKEN_2,
        )
        second_te = self.save_connection(
            second.id,
            "training_endurance",
            "te-2",
            access_token=ACCESS_TOKEN_3,
            refresh_token=REFRESH_TOKEN_3,
        )

        self.assertEqual(1, first_te.version)
        self.assertEqual(SCOPES, first_te.scopes)
        self.assertEqual(
            first_te,
            self.store.load_connection(first.id, "training_endurance"),
        )
        self.assertEqual(
            first_coros,
            self.store.load_connection(first.id, "coros"),
        )
        self.assertEqual(
            second_te,
            self.store.load_connection(second.id, "training_endurance"),
        )
        self.assertIsNone(self.store.load_connection(second.id, "coros"))
        self.assertIsNone(self.store.load_connection(999, "training_endurance"))
        nonces = _fetchall(self.path, "SELECT nonce FROM connections")
        self.assertEqual(len(nonces), len({nonce for (nonce,) in nonces}))

        with self.assertRaises(sqlite3.IntegrityError):
            self.save_connection(
                second.id,
                "training_endurance",
                "te-1",
                access_token="conflict-access",
                refresh_token="conflict-refresh",
            )
        self.assertEqual(
            second_te,
            self.store.load_connection(second.id, "training_endurance"),
        )

        rebound = self.save_connection(
            first.id,
            "coros",
            "coros-2",
            access_token=ACCESS_TOKEN_3,
            refresh_token=REFRESH_TOKEN_3,
        )
        self.assertEqual(2, rebound.version)
        self.assertEqual(
            [(1,)],
            _fetchall(
                self.path,
                "SELECT COUNT(*) FROM connections "
                "WHERE profile_id = ? AND provider = ?",
                (first.id, "coros"),
            ),
        )
        self.assertEqual(
            rebound,
            self.store.load_connection(first.id, "coros"),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.save_connection(999, "training_endurance", "te-999")

    def test_token_rotation_keeps_binding_version_and_rebind_changes_it(self) -> None:
        profile = self.create_profile()
        original = self.save_connection(profile.id, "training_endurance", "te-1")
        before = _fetchall(self.path, "SELECT nonce, ciphertext FROM connections")

        rotated = self.store.rotate_connection_tokens(
            profile.id,
            "training_endurance",
            "te-1",
            access_token=ACCESS_TOKEN_2,
            refresh_token=REFRESH_TOKEN_2,
            expires_at=2000.0,
        )
        self.assertEqual(1, rotated.version)
        self.assertEqual("te-1", rotated.external_id)
        self.assertEqual(SCOPES, rotated.scopes)
        self.assertEqual(ACCESS_TOKEN_2, rotated.access_token)
        self.assertEqual(REFRESH_TOKEN_2, rotated.refresh_token)
        self.assertEqual(2000.0, rotated.expires_at)
        self.assertEqual(
            rotated,
            self.store.load_connection(profile.id, "training_endurance"),
        )
        after = _fetchall(self.path, "SELECT nonce, ciphertext FROM connections")
        self.assertNotEqual(before, after)

        with self.assertRaises(ValueError):
            self.store.rotate_connection_tokens(
                profile.id,
                "training_endurance",
                "te-other",
                access_token=ACCESS_TOKEN_3,
                refresh_token=REFRESH_TOKEN_3,
                expires_at=3000.0,
            )
        self.assertEqual(
            rotated,
            self.store.load_connection(profile.id, "training_endurance"),
        )
        with self.assertRaises(ConnectionNotFoundError):
            self.store.rotate_connection_tokens(
                profile.id,
                "coros",
                "coros-1",
                access_token=ACCESS_TOKEN_3,
                refresh_token=REFRESH_TOKEN_3,
                expires_at=3000.0,
            )

        rebound = self.save_connection(
            profile.id,
            "training_endurance",
            "te-2",
            access_token=ACCESS_TOKEN_3,
            refresh_token=REFRESH_TOKEN_3,
            expires_at=3000.0,
        )
        self.assertEqual(2, rebound.version)
        self.assertEqual("te-2", rebound.external_id)
        self.assertEqual(
            rebound,
            self.store.load_connection(profile.id, "training_endurance"),
        )
        self.assertEqual(1, original.version)

    def test_ciphertext_tampering_and_aad_binding_rejected(self) -> None:
        first = self.create_profile(1001)
        second = self.create_profile(1002)
        self.save_connection(first.id, "training_endurance", "te-1")
        nonce, ciphertext = _fetchall(
            self.path,
            "SELECT nonce, ciphertext FROM connections "
            "WHERE profile_id = ? AND provider = ?",
            (first.id, "training_endurance"),
        )[0]

        _execute(
            self.path,
            "UPDATE connections SET ciphertext = ? "
            "WHERE profile_id = ? AND provider = ?",
            (ciphertext[:-1] + bytes([ciphertext[-1] ^ 1]), first.id, "training_endurance"),
        )
        with self.assertRaises(ConnectionDecryptionError):
            self.store.load_connection(first.id, "training_endurance")
        _execute(
            self.path,
            "UPDATE connections SET ciphertext = ?, nonce = ? "
            "WHERE profile_id = ? AND provider = ?",
            (
                ciphertext,
                bytes([nonce[0] ^ 1]) + nonce[1:],
                first.id,
                "training_endurance",
            ),
        )
        with self.assertRaises(ConnectionDecryptionError):
            self.store.load_connection(first.id, "training_endurance")
        _execute(
            self.path,
            "UPDATE connections SET nonce = ? WHERE profile_id = ? AND provider = ?",
            (nonce, first.id, "training_endurance"),
        )
        self.assertIsNotNone(
            self.store.load_connection(first.id, "training_endurance")
        )

        _execute(
            self.path,
            "UPDATE connections SET external_id = 'te-tampered' "
            "WHERE profile_id = ? AND provider = ?",
            (first.id, "training_endurance"),
        )
        with self.assertRaises(ConnectionDecryptionError):
            self.store.load_connection(first.id, "training_endurance")
        _execute(
            self.path,
            "UPDATE connections SET external_id = 'te-1' "
            "WHERE profile_id = ? AND provider = ?",
            (first.id, "training_endurance"),
        )

        _execute(
            self.path,
            "UPDATE connections SET provider = 'other-provider' "
            "WHERE profile_id = ? AND provider = ?",
            (first.id, "training_endurance"),
        )
        with self.assertRaises(ConnectionDecryptionError):
            self.store.load_connection(first.id, "other-provider")
        self.assertIsNone(
            self.store.load_connection(first.id, "training_endurance")
        )
        _execute(
            self.path,
            "UPDATE connections SET provider = 'training_endurance' "
            "WHERE profile_id = ? AND provider = ?",
            (first.id, "other-provider"),
        )

        _execute(
            self.path,
            "UPDATE connections SET profile_id = ? "
            "WHERE profile_id = ? AND provider = ?",
            (second.id, first.id, "training_endurance"),
        )
        with self.assertRaises(ConnectionDecryptionError):
            self.store.load_connection(second.id, "training_endurance")
        _execute(
            self.path,
            "UPDATE connections SET profile_id = ? "
            "WHERE profile_id = ? AND provider = ?",
            (first.id, second.id, "training_endurance"),
        )
        self.assertIsNotNone(
            self.store.load_connection(first.id, "training_endurance")
        )

    def test_wrong_key_or_version_does_not_overwrite_connection(self) -> None:
        profile = self.create_profile()
        original = self.save_connection(profile.id, "training_endurance", "te-1")
        query = (
            "SELECT profile_id, provider, external_id, expires_at, scopes, "
            "version, nonce, ciphertext FROM connections"
        )
        before = _fetchall(self.path, query)

        for bad_store in (
            ProfileStore(self.path, key=NEW_KEY, key_version=1),
            ProfileStore(self.path, key=KEY, key_version=2),
        ):
            with self.assertRaises(ConnectionDecryptionError):
                bad_store.load_connection(profile.id, "training_endurance")
            with self.assertRaises(ConnectionDecryptionError):
                bad_store.save_connection(
                    profile.id,
                    "training_endurance",
                    "te-changed",
                    access_token="bad-access",
                    refresh_token="bad-refresh",
                    expires_at=9999.0,
                    scopes=("training:read",),
                )
            with self.assertRaises(ConnectionDecryptionError):
                bad_store.rotate_connection_tokens(
                    profile.id,
                    "training_endurance",
                    "te-1",
                    access_token="bad-access",
                    refresh_token="bad-refresh",
                    expires_at=9999.0,
                )
            self.assertEqual(before, _fetchall(self.path, query))
            with self.assertRaises(ConnectionDecryptionError):
                bad_store.change_key(THIRD_KEY, 3)
            self.assertEqual(before, _fetchall(self.path, query))

        self.assertEqual(
            original,
            self.store.load_connection(profile.id, "training_endurance"),
        )
        with self.assertRaises(ValueError):
            ProfileStore(self.path, key=b"short", key_version=1)
        with self.assertRaises(ValueError):
            ProfileStore(self.path, key=KEY, key_version=0)

    def test_new_connection_rejects_wrong_key_for_existing_database(self) -> None:
        first = self.create_profile(1001)
        self.save_connection(first.id, "training_endurance", "te-1")
        second = self.create_profile(1002)
        query = (
            "SELECT profile_id, provider, external_id, expires_at, scopes, "
            "version, nonce, ciphertext FROM connections "
            "ORDER BY profile_id, provider"
        )
        before = _fetchall(self.path, query)

        for bad_store in (
            ProfileStore(self.path, key=NEW_KEY, key_version=1),
            ProfileStore(self.path, key=KEY, key_version=2),
        ):
            with self.assertRaises(ConnectionDecryptionError):
                bad_store.save_connection(
                    second.id,
                    "training_endurance",
                    "te-2",
                    access_token=ACCESS_TOKEN_2,
                    refresh_token=REFRESH_TOKEN_2,
                    expires_at=2000.0,
                    scopes=SCOPES,
                )
            self.assertEqual(before, _fetchall(self.path, query))
        self.assertIsNone(
            self.store.load_connection(second.id, "training_endurance")
        )

    def test_key_rotation_reencrypts_all_connections_permanently(self) -> None:
        first = self.create_profile(1001)
        second = self.create_profile(1002)
        first_connection = self.save_connection(
            first.id, "training_endurance", "te-1"
        )
        second_connection = self.save_connection(
            second.id,
            "training_endurance",
            "te-2",
            access_token=ACCESS_TOKEN_2,
            refresh_token=REFRESH_TOKEN_2,
            expires_at=2000.0,
        )
        query = (
            "SELECT profile_id, provider, external_id, expires_at, scopes, "
            "version, nonce, ciphertext FROM connections "
            "ORDER BY profile_id, provider"
        )
        before = _fetchall(self.path, query)

        self.store.change_key(NEW_KEY, 2)

        after = _fetchall(self.path, query)
        self.assertEqual(2, len(before))
        for previous, current in zip(before, after):
            self.assertEqual(previous[:6], current[:6])
            self.assertNotEqual(previous[6], current[6])
            self.assertNotEqual(previous[7], current[7])
        self.assertEqual(
            first_connection,
            self.store.load_connection(first.id, "training_endurance"),
        )
        self.assertEqual(
            second_connection,
            self.store.load_connection(second.id, "training_endurance"),
        )
        for key, version in ((KEY, 1), (KEY, 2), (NEW_KEY, 1)):
            with self.assertRaises(ConnectionDecryptionError):
                ProfileStore(
                    self.path, key=key, key_version=version
                ).load_connection(first.id, "training_endurance")
        reopened = ProfileStore(self.path, key=NEW_KEY, key_version=2)
        self.assertEqual(
            first_connection,
            reopened.load_connection(first.id, "training_endurance"),
        )

    def test_failed_key_rotation_rolls_back_all_connections(self) -> None:
        first = self.create_profile(1001)
        second = self.create_profile(1002)
        first_connection = self.save_connection(
            first.id, "training_endurance", "te-1"
        )
        self.save_connection(
            second.id, "training_endurance", "te-2"
        )
        ciphertext = _fetchall(
            self.path,
            "SELECT ciphertext FROM connections WHERE profile_id = ?",
            (second.id,),
        )[0][0]
        _execute(
            self.path,
            "UPDATE connections SET ciphertext = ? WHERE profile_id = ?",
            (ciphertext[:-1] + bytes([ciphertext[-1] ^ 1]), second.id),
        )
        query = (
            "SELECT profile_id, provider, external_id, expires_at, scopes, "
            "version, nonce, ciphertext FROM connections "
            "ORDER BY profile_id, provider"
        )
        before = _fetchall(self.path, query)

        with self.assertRaises(ConnectionDecryptionError):
            self.store.change_key(NEW_KEY, 2)

        self.assertEqual(before, _fetchall(self.path, query))
        self.assertEqual(
            first_connection,
            self.store.load_connection(first.id, "training_endurance"),
        )
        with self.assertRaises(ConnectionDecryptionError):
            ProfileStore(
                self.path, key=NEW_KEY, key_version=2
            ).load_connection(first.id, "training_endurance")

    def test_secrets_key_and_invitation_tokens_are_not_stored_in_plaintext(self) -> None:
        profile = self.create_profile()
        connection = self.save_connection(
            profile.id, "training_endurance", "te-1"
        )
        invitation_token = "synthetic-invitation-token-profile-store"
        digest = self.store.save_invitation_token(invitation_token)

        self.assertEqual(
            hashlib.sha256(invitation_token.encode("utf-8")).hexdigest(),
            digest,
        )
        self.assertEqual(
            [(digest,)],
            _fetchall(self.path, "SELECT token_hash FROM invitation_hashes"),
        )
        with closing(sqlite3.connect(self.path)) as database:
            columns = [
                row[1]
                for row in database.execute("PRAGMA table_info(connections)")
            ]
        for forbidden in ("access_token", "refresh_token", "key_version"):
            self.assertNotIn(forbidden, columns)
        data = self.path.read_bytes()
        for secret in (ACCESS_TOKEN, REFRESH_TOKEN, invitation_token):
            self.assertNotIn(secret.encode("utf-8"), data)
        self.assertNotIn(KEY, data)
        for secret in (ACCESS_TOKEN, REFRESH_TOKEN):
            self.assertNotIn(secret, repr(connection))
            self.assertNotIn(secret, str(connection))
        self.assertNotIn(KEY.decode("ascii"), repr(self.store))

        with self.assertRaises(sqlite3.IntegrityError):
            self.store.save_invitation_token(invitation_token)


    def test_delete_connection_changes_version_and_erases_tokens(self) -> None:
        profile = self.create_profile()
        original = self.save_connection(profile.id, "training_endurance", "te-1")
        self.assertEqual(1, original.version)

        self.assertTrue(
            self.store.delete_connection(profile.id, "training_endurance")
        )
        self.assertIsNone(
            self.store.load_connection(profile.id, "training_endurance")
        )
        self.assertEqual(
            [],
            _fetchall(
                self.path,
                "SELECT profile_id FROM connections "
                "WHERE profile_id = ? AND provider = ?",
                (profile.id, "training_endurance"),
            ),
        )
        reconnected = self.save_connection(
            profile.id,
            "training_endurance",
            "te-1",
            access_token=ACCESS_TOKEN_2,
            refresh_token=REFRESH_TOKEN_2,
        )
        self.assertEqual(2, reconnected.version)
        self.assertNotEqual(original.version, reconnected.version)
        self.assertEqual(
            reconnected,
            self.store.load_connection(profile.id, "training_endurance"),
        )

        self.assertFalse(
            self.store.delete_connection(
                profile.id,
                "training_endurance",
                expected_version=1,
            )
        )
        self.assertEqual(
            reconnected,
            self.store.load_connection(profile.id, "training_endurance"),
        )
        with self.assertRaises(ValueError):
            self.store.rotate_connection_tokens(
                profile.id,
                "training_endurance",
                "te-1",
                access_token=ACCESS_TOKEN_3,
                refresh_token=REFRESH_TOKEN_3,
                expires_at=3000.0,
                expected_version=1,
            )
        self.assertEqual(
            reconnected,
            self.store.load_connection(profile.id, "training_endurance"),
        )
        rotated = self.store.rotate_connection_tokens(
            profile.id,
            "training_endurance",
            "te-1",
            access_token=ACCESS_TOKEN_3,
            refresh_token=REFRESH_TOKEN_3,
            expires_at=3000.0,
            expected_version=2,
        )
        self.assertEqual(2, rotated.version)
        self.assertTrue(
            self.store.delete_connection(
                profile.id,
                "training_endurance",
                expected_version=2,
            )
        )
        third = self.save_connection(
            profile.id,
            "training_endurance",
            "te-1",
            access_token=ACCESS_TOKEN_2,
            refresh_token=REFRESH_TOKEN_2,
        )
        self.assertEqual(3, third.version)

    def test_migrates_schema_one_and_preserves_binding_version(self) -> None:
        profile = self.create_profile()
        self.save_connection(profile.id, "training_endurance", "te-1")
        _execute(self.path, "DROP TABLE connection_versions")
        _execute(self.path, "UPDATE schema_version SET version = 1 WHERE id = 1")

        migrated = ProfileStore(self.path, key=KEY, key_version=1)
        connection = migrated.load_connection(profile.id, "training_endurance")
        self.assertEqual(1, connection.version)
        self.assertEqual(
            [(1, SCHEMA_VERSION)],
            _fetchall(self.path, "SELECT id, version FROM schema_version"),
        )
        self.assertEqual(
            [(1, "training_endurance", 1)],
            _fetchall(
                self.path,
                "SELECT profile_id, provider, version FROM connection_versions",
            ),
        )
        self.assertTrue(
            migrated.delete_connection(profile.id, "training_endurance")
        )
        reconnected = migrated.save_connection(
            profile.id,
            "training_endurance",
            "te-1",
            access_token=ACCESS_TOKEN_2,
            refresh_token=REFRESH_TOKEN_2,
            expires_at=2000.0,
            scopes=SCOPES,
        )
        self.assertEqual(2, reconnected.version)


    def test_migrates_schema_two_and_old_hashes_are_not_activatable(self) -> None:
        path = self.directory / "schema-two.sqlite3"
        old_hash = hashlib.sha256(b"legacy-invitation-token").hexdigest()
        _execute(
            path,
            "CREATE TABLE schema_version "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL)",
        )
        _execute(path, "INSERT INTO schema_version (id, version) VALUES (1, 2)")
        _execute(
            path,
            "CREATE TABLE profiles (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "telegram_id INTEGER NOT NULL UNIQUE, status TEXT NOT NULL, "
            "timezone TEXT NOT NULL, notification_time TEXT NOT NULL, "
            "notifications_enabled INTEGER NOT NULL CHECK "
            "(notifications_enabled IN (0, 1)))",
        )
        _execute(
            path,
            "CREATE TABLE connections (profile_id INTEGER NOT NULL "
            "REFERENCES profiles(id), provider TEXT NOT NULL, "
            "external_id TEXT NOT NULL, expires_at REAL NOT NULL, "
            "scopes TEXT NOT NULL, version INTEGER NOT NULL CHECK (version >= 1), "
            "nonce BLOB NOT NULL UNIQUE, ciphertext BLOB NOT NULL, "
            "PRIMARY KEY (profile_id, provider), "
            "UNIQUE (provider, external_id))",
        )
        _execute(
            path,
            "CREATE TABLE connection_versions (profile_id INTEGER NOT NULL "
            "REFERENCES profiles(id), provider TEXT NOT NULL, "
            "version INTEGER NOT NULL CHECK (version >= 1), "
            "PRIMARY KEY (profile_id, provider))",
        )
        _execute(
            path,
            "CREATE TABLE invitation_hashes (token_hash TEXT PRIMARY KEY)",
        )
        _execute(
            path,
            "INSERT INTO invitation_hashes (token_hash) VALUES (?)",
            (old_hash,),
        )

        store = ProfileStore(path, key=KEY, key_version=1)
        claim = store.claim_invitation(
            "legacy-invitation-token", 1001, now=100.0
        )
        self.assertNotEqual("created", claim.outcome)
        self.assertIsNone(claim.profile)
        self.assertIsNone(store.get_profile_by_telegram_id(1001))
        self.assertEqual(
            [(1, SCHEMA_VERSION)],
            _fetchall(path, "SELECT id, version FROM schema_version"),
        )
        columns = {
            row[1]
            for row in _fetchall(path, "PRAGMA table_info(profiles)")
        }
        self.assertIn("deleted_at", columns)
        self.assertEqual(
            [(old_hash, 0, 0, None)],
            _fetchall(
                path,
                "SELECT token_hash, expires_at, revoked_at, claimed_by "
                "FROM invitation_hashes",
            ),
        )

    def test_profile_deletion_and_purge_remove_delivery_marks(self) -> None:
        first = self.create_profile(1001)
        second = self.create_profile(1002)
        state = NotificationState(self.path)
        state.mark_delivered(first.id, "daily", date(2026, 7, 21))
        state.mark_delivered(first.id, "daily", date(2026, 7, 22))
        state.mark_delivered(second.id, "daily", date(2026, 7, 21))

        self.assertTrue(
            self.store.delete_profile_data(first.id, deleted_at=100.0)
        )
        self.assertEqual(
            [(second.id, "2026-07-21")],
            _fetchall(
                self.path,
                "SELECT profile_id, day FROM notification_deliveries",
            ),
        )

        _execute(
            self.path,
            "UPDATE profiles SET status = 'deleted', deleted_at = 1 WHERE id = ?",
            (second.id,),
        )
        self.assertEqual(1, self.store.purge_deleted_profiles(50.0))
        self.assertEqual(
            [],
            _fetchall(
                self.path,
                "SELECT profile_id FROM notification_deliveries",
            ),
        )

    def test_invitations_are_hashed_one_time_and_refuse_invalid_states(self) -> None:
        token = "synthetic-invitation-token-one-time"
        invitation = self.store.create_invitation(
            token, created_at=1000.0, expires_at=2000.0
        )
        self.assertGreater(invitation.id, 0)
        self.assertEqual(
            hashlib.sha256(token.encode("utf-8")).hexdigest(),
            invitation.token_hash,
        )
        self.assertNotIn(token.encode("utf-8"), self.path.read_bytes())
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create_invitation(
                token, created_at=1000.0, expires_at=2000.0
            )

        claim = self.store.claim_invitation(token, 1001, now=1500.0)
        self.assertEqual("created", claim.outcome)
        self.assertIsNotNone(claim.profile)
        self.assertEqual("Europe/Moscow", claim.profile.timezone)
        self.assertEqual(time(7, 0), claim.profile.notification_time)
        self.assertTrue(claim.profile.notifications_enabled)
        repeated = self.store.claim_invitation(token, 1001, now=1600.0)
        self.assertEqual("already_claimed", repeated.outcome)
        self.assertEqual(claim.profile, repeated.profile)
        foreign = self.store.claim_invitation(token, 1002, now=1600.0)
        self.assertEqual("claimed", foreign.outcome)
        self.assertIsNone(self.store.get_profile_by_telegram_id(1002))
        missing = self.store.claim_invitation("unknown", 1003, now=1600.0)
        self.assertEqual("invalid", missing.outcome)

        expired_token = "synthetic-invitation-expired"
        self.store.create_invitation(
            expired_token, created_at=1000.0, expires_at=2000.0
        )
        expired = self.store.claim_invitation(expired_token, 1004, now=2000.0)
        self.assertEqual("expired", expired.outcome)
        self.assertIsNone(self.store.get_profile_by_telegram_id(1004))

        revoked_token = "synthetic-invitation-revoked"
        revoked = self.store.create_invitation(
            revoked_token, created_at=1000.0, expires_at=3000.0
        )
        self.assertTrue(self.store.revoke_invitation(revoked.id, now=1500.0))
        self.assertFalse(self.store.revoke_invitation(revoked.id, now=1600.0))
        self.assertFalse(
            self.store.revoke_invitation(invitation.id, now=1600.0)
        )
        self.assertEqual(
            "revoked",
            self.store.claim_invitation(revoked_token, 1005, now=1600.0).outcome,
        )
        self.assertIsNone(self.store.get_profile_by_telegram_id(1005))

    def test_claim_invitation_race_with_two_connections_creates_one_profile(self) -> None:
        token = "synthetic-race-invitation"
        self.store.create_invitation(token, created_at=1000.0, expires_at=5000.0)
        barrier = threading.Barrier(2)
        path = self.path

        def claim(telegram_id: int):
            store = ProfileStore(path, key=KEY, key_version=1)
            barrier.wait()
            return store.claim_invitation(token, telegram_id, now=2000.0)

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(claim, (1001, 1002)))
        outcomes = sorted(result.outcome for result in results)
        self.assertEqual(["claimed", "created"], outcomes)
        winner = next(result for result in results if result.outcome == "created")
        loser = next(result for result in results if result.outcome == "claimed")
        self.assertIn(winner.profile.telegram_id, (1001, 1002))
        loser_id = 1002 if winner.profile.telegram_id == 1001 else 1001
        self.assertIsNone(self.store.get_profile_by_telegram_id(loser_id))
        self.assertEqual(
            [(winner.profile.telegram_id,)],
            _fetchall(self.path, "SELECT telegram_id FROM profiles"),
        )
        self.assertEqual(
            [(winner.profile.telegram_id,)],
            _fetchall(self.path, "SELECT claimed_by FROM invitation_hashes"),
        )

    def test_shared_invitation_claims_many_and_revoke_blocks_new_claims(self) -> None:
        token = "synthetic-shared-invitation"
        invitation = self.store.create_invitation(
            token, created_at=1000.0, expires_at=2000.0, kind="shared"
        )
        self.assertEqual("shared", invitation.kind)
        self.assertIsNone(invitation.claimed_by)

        first = self.store.claim_invitation(token, 1001, now=1100.0)
        second = self.store.claim_invitation(token, 1002, now=1200.0)
        self.assertEqual("created", first.outcome)
        self.assertEqual("created", second.outcome)
        self.assertEqual(1001, first.profile.telegram_id)
        self.assertEqual(1002, second.profile.telegram_id)

        repeated = self.store.claim_invitation(token, 1001, now=1300.0)
        self.assertEqual("already_registered", repeated.outcome)
        self.assertEqual(first.profile, repeated.profile)
        self.assertEqual(2, len(self.store.list_profiles()))

        listed = self.store.list_invitations()[0]
        self.assertEqual("shared", listed.kind)
        self.assertIsNone(listed.claimed_by)
        self.assertEqual(2, listed.claimed_count)
        self.assertEqual(
            "blocked",
            self._claim_after_status(token, 1002, "blocked"),
        )
        self.assertEqual(
            "deleted",
            self._claim_after_status(token, 1001, "deleted"),
        )

        self.assertTrue(self.store.revoke_invitation(invitation.id, now=1400.0))
        self.assertFalse(self.store.revoke_invitation(invitation.id, now=1500.0))
        revoked = self.store.claim_invitation(token, 1003, now=1600.0)
        self.assertEqual("revoked", revoked.outcome)
        self.assertIsNone(self.store.get_profile_by_telegram_id(1003))
        self.assertEqual(
            [(1001, 1100.0), (1002, 1200.0)],
            _fetchall(
                self.path,
                "SELECT telegram_id, claimed_at FROM invitation_claims "
                "WHERE invitation_id = ? ORDER BY telegram_id",
                (invitation.id,),
            ),
        )

    def _claim_after_status(self, token: str, telegram_id: int, status: str) -> str:
        profile = self.store.get_profile_by_telegram_id(telegram_id)
        self.store.set_profile_status(profile.id, status)
        return self.store.claim_invitation(
            token, telegram_id, now=1350.0
        ).outcome

    def test_shared_invitation_race_with_three_connections_creates_all_profiles(
        self,
    ) -> None:
        token = "synthetic-shared-race-invitation"
        self.store.create_invitation(
            token, created_at=1000.0, expires_at=5000.0, kind="shared"
        )
        barrier = threading.Barrier(3)
        path = self.path

        def claim(telegram_id: int):
            store = ProfileStore(path, key=KEY, key_version=1)
            barrier.wait()
            return store.claim_invitation(token, telegram_id, now=2000.0)

        with ThreadPoolExecutor(max_workers=3) as executor:
            results = list(executor.map(claim, (1001, 1002, 1003)))
        self.assertEqual(["created", "created", "created"], [r.outcome for r in results])
        self.assertEqual(
            [(1001,), (1002,), (1003,)],
            _fetchall(self.path, "SELECT telegram_id FROM profiles ORDER BY telegram_id"),
        )
        self.assertEqual(3, self.store.list_invitations()[0].claimed_count)

    def test_purge_removes_only_shared_claim_and_keeps_shared_link_active(self) -> None:
        shared = self.store.create_invitation(
            "shared-purge-token",
            created_at=1000.0,
            expires_at=5000.0,
            kind="shared",
        )
        single = self.store.create_invitation(
            "single-purge-token", created_at=1000.0, expires_at=5000.0
        )
        first = self.store.claim_invitation(
            "shared-purge-token", 1001, now=1100.0
        ).profile
        self.store.claim_invitation("shared-purge-token", 1002, now=1100.0)
        single_profile = self.store.claim_invitation(
            "single-purge-token", 1003, now=1100.0
        ).profile
        self.store.delete_profile_data(first.id, deleted_at=100.0)
        self.store.delete_profile_data(single_profile.id, deleted_at=100.0)

        self.assertEqual(2, self.store.purge_deleted_profiles(200.0))
        invitations = {invitation.id: invitation for invitation in self.store.list_invitations()}
        self.assertIn(shared.id, invitations)
        self.assertEqual(1, invitations[shared.id].claimed_count)
        self.assertNotIn(single.id, invitations)
        self.assertEqual(
            [(shared.id, 1002)],
            _fetchall(
                self.path,
                "SELECT invitation_id, telegram_id FROM invitation_claims",
            ),
        )
        replacement = self.store.claim_invitation(
            "shared-purge-token", 1004, now=1500.0
        )
        self.assertEqual("created", replacement.outcome)
        self.assertEqual(2, self.store.list_invitations()[0].claimed_count)

    def test_migrates_schema_four_and_backfills_invitation_claims(self) -> None:
        invitation = self.store.create_invitation(
            "legacy-claimed-v4", created_at=1000.0, expires_at=5000.0
        )
        profile = self.store.claim_invitation(
            "legacy-claimed-v4", 1001, now=1500.0
        ).profile
        self.assertIsNotNone(profile)
        _execute(self.path, "DROP TABLE invitation_claims")
        _execute(
            self.path,
            "ALTER TABLE invitation_hashes RENAME TO invitation_hashes_v5",
        )
        _execute(
            self.path,
            "CREATE TABLE invitation_hashes ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "token_hash TEXT NOT NULL UNIQUE, "
            "created_at REAL NOT NULL, "
            "expires_at REAL NOT NULL, "
            "claimed_by INTEGER, "
            "claimed_at REAL, "
            "revoked_at REAL)",
        )
        _execute(
            self.path,
            "INSERT INTO invitation_hashes "
            "(id, token_hash, created_at, expires_at, claimed_by, claimed_at, "
            "revoked_at) "
            "SELECT id, token_hash, created_at, expires_at, claimed_by, "
            "claimed_at, revoked_at FROM invitation_hashes_v5",
        )
        _execute(self.path, "DROP TABLE invitation_hashes_v5")
        _execute(
            self.path,
            "UPDATE schema_version SET version = 4 WHERE id = 1",
        )

        migrated = ProfileStore(self.path, key=KEY, key_version=1)
        listings = migrated.list_invitations()
        self.assertEqual(
            [(1, SCHEMA_VERSION)],
            _fetchall(self.path, "SELECT id, version FROM schema_version"),
        )
        listed = listings[0]
        self.assertEqual("single", listed.kind)
        self.assertEqual(1, listed.claimed_count)
        self.assertEqual(
            [(invitation.id, 1001, 1500.0)],
            _fetchall(
                self.path,
                "SELECT invitation_id, telegram_id, claimed_at "
                "FROM invitation_claims",
            ),
        )
        self.assertEqual(
            "claimed",
            migrated.claim_invitation(
                "legacy-claimed-v4", 1002, now=1600.0
            ).outcome,
        )

    def test_profile_settings_delete_and_retention_cleanup(self) -> None:
        profile = self.create_profile(1001)
        self.save_connection(profile.id, "training_endurance", "te-1")
        updated = self.store.update_profile_settings(
            profile.id,
            timezone="UTC",
            notification_time=time(8, 30),
            notifications_enabled=False,
        )
        self.assertEqual("UTC", updated.timezone)
        self.assertEqual(time(8, 30), updated.notification_time)
        self.assertFalse(updated.notifications_enabled)
        self.assertEqual(
            "blocked", self.store.set_profile_status(profile.id, "blocked").status
        )
        self.assertEqual(
            "active", self.store.set_profile_status(profile.id, "active").status
        )
        self.assertIsNone(
            self.store.update_profile_settings(
                999,
                timezone="UTC",
                notification_time=time(8, 30),
                notifications_enabled=False,
            )
        )
        self.assertIsNone(self.store.set_profile_status(999, "blocked"))

        self.assertTrue(
            self.store.delete_profile_data(profile.id, deleted_at=100.0)
        )
        self.assertFalse(
            self.store.delete_profile_data(profile.id, deleted_at=100.0)
        )
        deleted = self.store.get_profile(profile.id)
        self.assertEqual("deleted", deleted.status)
        self.assertEqual(100.0, deleted.deleted_at)
        self.assertIsNone(
            self.store.load_connection(profile.id, "training_endurance")
        )
        second = self.create_profile(1002)
        self.save_connection(second.id, "training_endurance", "te-2")
        self.assertTrue(
            self.store.delete_profile_data(second.id, deleted_at=500.0)
        )

        self.assertEqual(1, self.store.purge_deleted_profiles(100.0))
        self.assertIsNone(self.store.get_profile(profile.id))
        self.assertEqual(
            "deleted", self.store.get_profile(second.id).status
        )
        self.assertEqual(
            [],
            _fetchall(
                self.path,
                "SELECT profile_id FROM connection_versions WHERE profile_id = ?",
                (profile.id,),
            ),
        )
        self.assertEqual(1, self.store.purge_deleted_profiles(500.0))
        self.assertIsNone(self.store.get_profile(second.id))
        self.assertEqual(
            [], _fetchall(self.path, "SELECT id FROM profiles")
        )


def _fetchall(path: Path, query: str, params: tuple = ()) -> list[tuple]:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(query, params).fetchall()


def _execute(path: Path, query: str, params: tuple = ()) -> None:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(query, params)
        connection.commit()


if __name__ == "__main__":
    unittest.main()
