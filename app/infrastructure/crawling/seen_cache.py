"""
SQLite-backed 'already processed' URL cache, per source slug.

Rows:
    slug            TEXT   — source identifier (e.g. "caodang_fpt")
    url             TEXT   — normalized article URL (unique per slug)
    first_seen_iso  TEXT   — ISO8601 timestamp (VN TZ) when first stored
    publish_dt_iso  TEXT   — parsed publish datetime, or "" if unknown

Only URLs that reached the *screenshot* stage are marked seen — see
`ListingHarvester.capture_all` caller. That way a failed classification
or summarization can be retried on the next run.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from pathlib import Path


class SeenCache:
    """Thread-safe SQLite wrapper. One DB per pipeline run, shared across sources."""

    def __init__(self, db_path: str | Path = "./tmp/outputs/seen_links.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,   # autocommit
        )
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS seen_urls (
                slug            TEXT NOT NULL,
                url             TEXT NOT NULL,
                first_seen_iso  TEXT NOT NULL,
                publish_dt_iso  TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (slug, url)
            )
        """)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_slug ON seen_urls(slug)"
        )

    def has(self, slug: str, url: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "SELECT 1 FROM seen_urls WHERE slug = ? AND url = ? LIMIT 1",
                (slug, url),
            )
            return cur.fetchone() is not None

    def filter_new(self, slug: str, urls: list[str]) -> list[str]:
        """Return only URLs not yet in the cache for this slug."""
        if not urls:
            return []
        with self._lock:
            placeholders = ",".join("?" * len(urls))
            cur = self._conn.execute(
                f"SELECT url FROM seen_urls WHERE slug = ? AND url IN ({placeholders})",
                (slug, *urls),
            )
            seen = {row[0] for row in cur.fetchall()}
        return [u for u in urls if u not in seen]

    def mark(
        self,
        slug: str,
        url: str,
        publish_dt_iso: str = "",
    ) -> None:
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO seen_urls (slug, url, first_seen_iso, publish_dt_iso) "
                "VALUES (?, ?, ?, ?)",
                (slug, url, now_iso, publish_dt_iso),
            )

    def mark_many(
        self,
        slug: str,
        rows: list[tuple[str, str]],
    ) -> None:
        """rows: list of (url, publish_dt_iso)."""
        if not rows:
            return
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self._conn.executemany(
                "INSERT OR IGNORE INTO seen_urls (slug, url, first_seen_iso, publish_dt_iso) "
                "VALUES (?, ?, ?, ?)",
                [(slug, url, now_iso, dt) for url, dt in rows],
            )

    def count(self, slug: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "SELECT COUNT(*) FROM seen_urls WHERE slug = ?", (slug,)
            )
            return int(cur.fetchone()[0])

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_singleton: SeenCache | None = None
_singleton_lock = threading.Lock()


def get_seen_cache(db_path: str | Path = "./tmp/outputs/seen_links.db") -> SeenCache:
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = SeenCache(db_path=db_path)
    return _singleton
