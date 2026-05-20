from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

_DB_DIR = Path.home() / ".moodle-downloader"
_DB_PATH = _DB_DIR / "downloads.db"


def _conn() -> sqlite3.Connection:
    _DB_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(_DB_PATH), check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _conn() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS downloads (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                course_name    TEXT,
                section_name   TEXT,
                filename       TEXT,
                url            TEXT UNIQUE,
                file_path      TEXT,
                file_type      TEXT,
                status         TEXT DEFAULT 'pending',
                downloaded_at  TIMESTAMP
            )
        """)
        # Add file_type column if upgrading from old schema
        try:
            c.execute("ALTER TABLE downloads ADD COLUMN file_type TEXT")
        except Exception:
            pass
        c.commit()


def upsert_file(course_name: str, section_name: str, filename: str,
                url: str, file_type: str = "FILE") -> None:
    with _conn() as c:
        c.execute(
            """INSERT OR IGNORE INTO downloads
               (course_name, section_name, filename, url, file_type, status)
               VALUES (?, ?, ?, ?, ?, 'pending')""",
            (course_name, section_name, filename, url, file_type),
        )
        c.commit()


def get_status(url: str) -> str:
    with _conn() as c:
        row = c.execute("SELECT status FROM downloads WHERE url=?", (url,)).fetchone()
        return row["status"] if row else "unknown"


def is_downloaded(url: str) -> bool:
    return get_status(url) == "done"


def mark_downloading(url: str) -> None:
    with _conn() as c:
        c.execute("UPDATE downloads SET status='downloading' WHERE url=?", (url,))
        c.commit()


def mark_done(url: str, file_path: str = "") -> None:
    with _conn() as c:
        c.execute(
            "UPDATE downloads SET status='done', file_path=?, downloaded_at=? WHERE url=?",
            (file_path, datetime.now().isoformat(), url),
        )
        c.commit()


def mark_failed(url: str) -> None:
    with _conn() as c:
        c.execute("UPDATE downloads SET status='failed' WHERE url=?", (url,))
        c.commit()


def mark_saved_link(url: str, file_path: str = "") -> None:
    with _conn() as c:
        c.execute(
            "UPDATE downloads SET status='saved_link', file_path=?, downloaded_at=? WHERE url=?",
            (file_path, datetime.now().isoformat(), url),
        )
        c.commit()


def get_history() -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM downloads ORDER BY downloaded_at DESC LIMIT 500"
        ).fetchall()
        return [dict(r) for r in rows]
