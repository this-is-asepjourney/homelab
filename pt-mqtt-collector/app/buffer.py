"""Persistent SQLite FIFO queue for buffering MQTT messages during disconnects."""

from dataclasses import dataclass
from pathlib import Path
import sqlite3
import threading
import time
from typing import Iterable, List


@dataclass(frozen=True)
class QueuedMessage:
    """Single buffered MQTT message awaiting delivery to the destination broker."""

    row_id: int
    topic: str
    payload: bytes
    qos: int
    retain: bool
    created_at: float


class SQLiteBuffer:
    """Thread-safe persistent FIFO queue backed by SQLite in WAL mode."""

    def __init__(self, db_path: str, max_messages: int = 100000) -> None:
        self.db_path = db_path
        self.max_messages = max(1, int(max_messages))
        self._lock = threading.Lock()

        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS queued_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic TEXT NOT NULL,
                payload BLOB NOT NULL,
                qos INTEGER NOT NULL DEFAULT 1,
                retain INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            )
            """
        )
        self._conn.commit()

    def enqueue(self, topic: str, payload: bytes, qos: int = 1, retain: bool = False) -> int:
        """Append a message to the FIFO buffer and prune oldest rows if capacity is exceeded."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO queued_messages (topic, payload, qos, retain, created_at) VALUES (?, ?, ?, ?, ?)",
                (topic, sqlite3.Binary(payload), int(qos), 1 if retain else 0, time.time()),
            )
            self._prune_overflow_locked()
            self._conn.commit()
            return int(cur.lastrowid)

    def _prune_overflow_locked(self) -> int:
        total = self._conn.execute("SELECT COUNT(*) FROM queued_messages").fetchone()[0]
        overflow = int(total) - self.max_messages
        if overflow <= 0:
            return 0
        cur = self._conn.execute(
            """
            DELETE FROM queued_messages
            WHERE id IN (
                SELECT id FROM queued_messages ORDER BY id ASC LIMIT ?
            )
            """,
            (overflow,),
        )
        return int(cur.rowcount or 0)

    def prune_overflow(self) -> int:
        """Manually trim oldest entries if the buffer exceeds max_messages."""
        with self._lock:
            deleted = self._prune_overflow_locked()
            if deleted:
                self._conn.commit()
            return deleted

    def peek_batch(self, limit: int = 100) -> List[QueuedMessage]:
        """Read up to `limit` oldest messages in FIFO order without removing them."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, topic, payload, qos, retain, created_at FROM queued_messages ORDER BY id ASC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [
            QueuedMessage(
                row_id=int(r[0]),
                topic=str(r[1]),
                payload=bytes(r[2]),
                qos=int(r[3]),
                retain=bool(r[4]),
                created_at=float(r[5]),
            )
            for r in rows
        ]

    def delete_ids(self, row_ids: Iterable[int]) -> int:
        """Delete delivered messages by row ID."""
        ids = [int(i) for i in row_ids]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self._lock:
            cur = self._conn.execute(
                f"DELETE FROM queued_messages WHERE id IN ({placeholders})",
                ids,
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    def count(self) -> int:
        """Return total messages currently waiting in the persistent queue."""
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM queued_messages").fetchone()
        return int(row[0]) if row else 0

    def close(self) -> None:
        """Close the SQLite connection cleanly."""
        with self._lock:
            self._conn.close()
