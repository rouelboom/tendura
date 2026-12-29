"""Локальное состояние отправленных ежедневных уведомлений."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import date
from pathlib import Path


class NotificationState:
    def __init__(self, path: Path) -> None:
        self._path = path

    def was_sent(self, day: date) -> bool:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM daily_notifications WHERE day = ?", (day.isoformat(),)
            ).fetchone()
        return row is not None

    def mark_sent(self, day: date) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO daily_notifications(day) VALUES (?)",
                (day.isoformat(),),
            )

    def was_delivered(self, profile_id: int, kind: str, day: date) -> bool:
        with self._connection() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS notification_deliveries "
                "(profile_id INTEGER NOT NULL, kind TEXT NOT NULL, day TEXT NOT NULL, "
                "PRIMARY KEY (profile_id, kind, day))"
            )
            row = connection.execute(
                "SELECT 1 FROM notification_deliveries "
                "WHERE profile_id = ? AND kind = ? AND day = ?",
                (profile_id, kind, day.isoformat()),
            ).fetchone()
        return row is not None

    def mark_delivered(self, profile_id: int, kind: str, day: date) -> None:
        with self._connection() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS notification_deliveries "
                "(profile_id INTEGER NOT NULL, kind TEXT NOT NULL, day TEXT NOT NULL, "
                "PRIMARY KEY (profile_id, kind, day))"
            )
            connection.execute(
                "INSERT OR IGNORE INTO notification_deliveries(profile_id, kind, day) "
                "VALUES (?, ?, ?)",
                (profile_id, kind, day.isoformat()),
            )

    def coros_transition(self, category: str, now: float, since: float | None = None) -> bool:
        """Сохранить состояние и определить, нужно ли отправить уведомление."""
        if category == "unknown":
            return False
        with self._connection() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS coros_notifications "
                "(id INTEGER PRIMARY KEY CHECK(id = 1), category TEXT NOT NULL, "
                "since REAL NOT NULL, notified TEXT, sent_at REAL)"
            )
            row = connection.execute(
                "SELECT category, since, notified, sent_at FROM coros_notifications WHERE id = 1"
            ).fetchone()
            if row is None:
                row = (category, now if since is None else since, None, None)
                connection.execute(
                    "INSERT INTO coros_notifications VALUES (1, ?, ?, NULL, NULL)",
                    (category, row[1]),
                )
            elif row[0] != category:
                connection.execute(
                    "UPDATE coros_notifications SET category = ?, since = ? WHERE id = 1",
                    (category, now if since is None else since),
                )
                row = (category, now if since is None else since, row[2], row[3])
            elif category == "temporary" and since is not None and since > row[1]:
                connection.execute("UPDATE coros_notifications SET since = ? WHERE id = 1", (since,))
                row = (category, since, row[2], row[3])
            _, since, notified, sent_at = row
            if category == "healthy":
                return notified in ("authorization", "temporary")
            if category == "temporary" and now - since < 86400:
                return False
            return category in ("authorization", "temporary") and (
                notified != category or sent_at is None or now - sent_at >= 7 * 86400
            )

    @staticmethod
    def _mcp_table(connection):
        connection.execute("CREATE TABLE IF NOT EXISTS coros_mcp (id INTEGER PRIMARY KEY, category TEXT, since REAL, generation TEXT)")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(coros_mcp)")}
        if "generation" not in columns:
            connection.execute("ALTER TABLE coros_mcp ADD COLUMN generation TEXT")

    def record_mcp(self, category: str, now: float, generation: str | None = None) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._mcp_table(connection)
            connection.execute(
                "INSERT INTO coros_mcp (id, category, since, generation) VALUES (1, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET since = CASE WHEN category = excluded.category "
                "AND (category = 'temporary' OR generation IS excluded.generation) "
                "THEN since ELSE excluded.since END, "
                "category = excluded.category, generation = excluded.generation", (category, now, generation)
            )

    def mcp_state(self, generation: str | None = None):
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._mcp_table(connection)
            if generation is None:
                return connection.execute("SELECT category, since FROM coros_mcp WHERE id = 1").fetchone()
            row = connection.execute(
                "SELECT category, since, generation FROM coros_mcp WHERE id = 1"
            ).fetchone()
            if row is None:
                return None
            if row[0] == "temporary" or row[2] == generation:
                return row[:2]
            return ("unknown", row[1])

    def mark_coros_sent(self, category: str, now: float) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE coros_notifications SET notified = ?, sent_at = ? "
                "WHERE id = 1 AND category = ?", (category, now, category)
            )

    @contextmanager
    def _connection(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self._path)
        try:
            with connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS daily_notifications (day TEXT PRIMARY KEY)"
                )
                yield connection
        finally:
            connection.close()
