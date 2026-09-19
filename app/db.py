"""Short SQLite transactions, foreign keys and WAL on every connection."""
from contextlib import contextmanager
import sqlite3
from typing import Iterator

from app.config import ROOT, settings


@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(str(settings.db_path), timeout=15)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA busy_timeout=15000")
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def init_db() -> None:
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    with get_db() as conn:
        conn.executescript((ROOT / "data/schema.sql").read_text(encoding="utf-8"))
        # Additive migrations preserve the supplied specification and existing data.
        columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "is_guest" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN is_guest INTEGER NOT NULL DEFAULT 0")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(documents)")}
        if "description" not in columns:
            conn.execute("ALTER TABLE documents ADD COLUMN description TEXT NOT NULL DEFAULT ''")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS progress_events (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                event TEXT NOT NULL,
                ts INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS app_meta (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            ) WITHOUT ROWID;
            CREATE UNIQUE INDEX IF NOT EXISTS idx_quiz_once
                ON quiz_answers(session_id, question_id);
        """)
        conn.execute("INSERT OR IGNORE INTO app_meta VALUES('language_data_version','0')")
        for table in ("lexicon", "simplify", "morph_rules"):
            for action in ("INSERT", "UPDATE", "DELETE"):
                conn.execute(f"""CREATE TRIGGER IF NOT EXISTS revision_{table}_{action.lower()}
                    AFTER {action} ON {table} BEGIN
                        UPDATE app_meta SET value=CAST(value AS INTEGER)+1 WHERE key='language_data_version';
                    END""")


def language_revision() -> str:
    with get_db() as conn:
        row = conn.execute("SELECT value FROM app_meta WHERE key='language_data_version'").fetchone()
    return row[0] if row else "0"
