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
        for name, definition in (("audience", "TEXT NOT NULL DEFAULT 'adults'"),
                                 ("content_rating", "TEXT NOT NULL DEFAULT 'unreviewed'"),
                                 ("genre", "TEXT NOT NULL DEFAULT 'story'")):
            if name not in columns:
                conn.execute(f"ALTER TABLE documents ADD COLUMN {name} {definition}")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(quiz_questions)")}
        if "language" not in columns:
            conn.execute("ALTER TABLE quiz_questions ADD COLUMN language TEXT NOT NULL DEFAULT 'tt'")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(lexicon)")}
        for name, definition in (
            ("simple_word_id", "INTEGER REFERENCES simple_words(id) ON DELETE SET NULL"),
            ("level_source", "TEXT NOT NULL DEFAULT 'frequency-estimate'"),
            ("level_reviewed", "INTEGER NOT NULL DEFAULT 0"),
            ("mapping_status", "TEXT NOT NULL DEFAULT 'none'"),
            ("mapping_relation", "TEXT NOT NULL DEFAULT 'synonym'"),
            ("mapping_source", "TEXT"),
            ("translation_source", "TEXT"),
        ):
            if name not in columns:
                conn.execute(f"ALTER TABLE lexicon ADD COLUMN {name} {definition}")
        if "translation_source" not in columns:
            # Dictionary glosses predate the column; machine translations are marked by their own seed.
            conn.execute("""UPDATE lexicon SET translation_source='apertium-tat-rus'
                            WHERE source LIKE 'apertium%' AND translation_ru IS NOT NULL AND trim(translation_ru)<>''""")
        from app.account_schema import ensure_account_schema
        ensure_account_schema(conn)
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
            CREATE TABLE IF NOT EXISTS help_events (
                id INTEGER PRIMARY KEY,
                session_id INTEGER NOT NULL REFERENCES reading_sessions(id) ON DELETE CASCADE,
                page_no INTEGER NOT NULL,
                action TEXT NOT NULL,
                ts INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_help_session_page ON help_events(session_id, page_no);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_quiz_once
                ON quiz_answers(session_id, question_id);
            CREATE INDEX IF NOT EXISTS idx_lexicon_simple ON lexicon(simple_word_id);
            CREATE INDEX IF NOT EXISTS idx_documents_owner_created ON documents(owner_id,created_at DESC,id DESC);
            -- One simplification per text and level serves every reader: the lookup ignores user_id.
            CREATE INDEX IF NOT EXISTS idx_adapt_shared
                ON adaptations(doc_id, page_no, scope, knobs_hash, validated);
        """)
        conn.execute("INSERT OR IGNORE INTO app_meta VALUES('language_data_version','0')")
        for table in ("lexicon", "simple_words", "simplify", "morph_rules"):
            for action in ("INSERT", "UPDATE", "DELETE"):
                conn.execute(f"""CREATE TRIGGER IF NOT EXISTS revision_{table}_{action.lower()}
                    AFTER {action} ON {table} BEGIN
                        UPDATE app_meta SET value=CAST(value AS INTEGER)+1 WHERE key='language_data_version';
                    END""")


def language_revision() -> str:
    with get_db() as conn:
        row = conn.execute("SELECT value FROM app_meta WHERE key='language_data_version'").fetchone()
    return row[0] if row else "0"
