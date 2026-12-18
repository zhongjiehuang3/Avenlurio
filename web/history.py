import logging
import sqlite3
import time
from contextlib import closing, contextmanager


PAGE_SIZE = 50
MAX_VISIT_ID = (1 << 63) - 1


class BrowsingHistory:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS visits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    url TEXT NOT NULL,
                    visited_at INTEGER NOT NULL
                )
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA secure_delete = ON")
            yield db

    def record(self, url):
        with self.connect() as db:
            db.execute(
                "INSERT INTO visits (url, visited_at) VALUES (?, ?)",
                (url, time.time_ns() // 1_000_000),
            )

    def entries(self, before):
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, url, visited_at FROM visits "
                "WHERE id < COALESCE(?, ?) ORDER BY id DESC LIMIT ?",
                (before, MAX_VISIT_ID, PAGE_SIZE + 1),
            ).fetchall()
        entries = [
            {"id": visit_id, "url": url, "visitedAt": visited_at}
            for visit_id, url, visited_at in rows[:PAGE_SIZE]
        ]
        return {
            "entries": entries,
            "nextBefore": entries[-1]["id"] if len(rows) > PAGE_SIZE else None,
        }

    def delete(self, visit_id):
        with self.connect() as db:
            if visit_id is None:
                db.execute("DELETE FROM visits")
                db.commit()
                try:
                    db.execute("VACUUM")
                except sqlite3.Error as error:
                    logging.warning("Could not compact browsing history: %s", error)
            else:
                db.execute("DELETE FROM visits WHERE id = ?", (visit_id,))
