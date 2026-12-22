import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional


class HistoryLedger:
    """Standalone SQLite ledger tracking Quick Transcode history and lifetime savings."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 30000;")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source_path TEXT NOT NULL,
                        filename TEXT NOT NULL,
                        original_size INTEGER NOT NULL,
                        converted_size INTEGER DEFAULT 0,
                        saved_bytes INTEGER DEFAULT 0,
                        profile TEXT NOT NULL,
                        output_path TEXT DEFAULT '',
                        status TEXT NOT NULL,
                        trashed_original INTEGER DEFAULT 0,
                        completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(source_path, original_size)
                    );
                    CREATE INDEX IF NOT EXISTS idx_qt_hist_source ON history(source_path);
                    CREATE INDEX IF NOT EXISTS idx_qt_hist_status ON history(status);
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def record(
        self,
        source_path: str,
        filename: str,
        original_size: int,
        converted_size: int,
        saved_bytes: int,
        profile: str,
        output_path: str,
        status: str,
        trashed_original: bool = False,
    ) -> None:
        """Upsert a completed or already_optimal transcode entry."""
        norm_source = str(Path(source_path).resolve())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO history (
                        source_path, filename, original_size, converted_size,
                        saved_bytes, profile, output_path, status, trashed_original, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                    ON CONFLICT(source_path, original_size) DO UPDATE SET
                        filename = excluded.filename,
                        converted_size = excluded.converted_size,
                        saved_bytes = excluded.saved_bytes,
                        profile = excluded.profile,
                        output_path = excluded.output_path,
                        status = excluded.status,
                        trashed_original = excluded.trashed_original,
                        completed_at = datetime('now')
                    """,
                    (
                        norm_source,
                        filename,
                        int(original_size),
                        int(converted_size),
                        int(saved_bytes),
                        profile,
                        str(output_path or ""),
                        status,
                        1 if trashed_original else 0,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def mark_trashed(self, source_path: str, original_size: int) -> None:
        """Mark an existing history record's original as moved to Recycle Bin."""
        norm_source = str(Path(source_path).resolve())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    UPDATE history
                    SET trashed_original = 1
                    WHERE source_path = ? AND original_size = ?
                    """,
                    (norm_source, int(original_size)),
                )
                conn.commit()
            finally:
                conn.close()

    def lookup(self, source_path: str, original_size: int) -> Optional[Dict[str, Any]]:
        """Check whether an exact source path + byte size was already processed."""
        norm_source = str(Path(source_path).resolve())
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT * FROM history
                    WHERE source_path = ? AND original_size = ?
                    LIMIT 1
                    """,
                    (norm_source, int(original_size)),
                ).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()

    def get_lifetime_stats(self) -> Dict[str, int]:
        """Return cumulative bytes saved and count of completed encodes."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT
                        COALESCE(SUM(saved_bytes), 0) AS total_saved_bytes,
                        COUNT(*) AS total_count
                    FROM history
                    WHERE status = 'completed'
                    """
                ).fetchone()
                return {
                    "total_saved_bytes": int(row["total_saved_bytes"]) if row else 0,
                    "total_count": int(row["total_count"]) if row else 0,
                }
            finally:
                conn.close()

    def list_recent(self, limit: int = 50) -> List[Dict[str, Any]]:
        """List most recent history rows."""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM history ORDER BY id DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()
