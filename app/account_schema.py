"""Additive account migrations and explicit proficiency preferences."""
import time

LEVELS = ("A1", "A2", "B1", "B2", "C1", "C2")
GENRES = {
    "story": "Рассказы",
    "fairy_tale": "Сказки и легенды",
    "poetry": "Стихи",
    "nature": "Природа и наука",
    "history": "История и культура",
    "everyday": "Повседневная жизнь",
    "textbook": "Учебные тексты",
}
DEFAULT_GENRE = "story"


def ensure_account_schema(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    for name, definition in (
        ("is_admin", "INTEGER NOT NULL DEFAULT 0"),
        ("audience", "TEXT NOT NULL DEFAULT 'adults'"),
        ("placement_completed", "INTEGER NOT NULL DEFAULT 0"),
        ("birth_year", "INTEGER"),
        ("genres", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE users ADD COLUMN {name} {definition}")
    conn.execute("""CREATE TABLE IF NOT EXISTS admin_events (
        id INTEGER PRIMARY KEY,
        actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        action TEXT NOT NULL,
        subject TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )""")


def parse_level(value):
    value = str(value or "").strip().upper()
    if value not in LEVELS:
        raise ValueError("Выберите уровень от A1 до C2.")
    return LEVELS.index(value) + 1


def parse_genre(value):
    if value not in GENRES:
        raise ValueError("Выберите жанр из списка.")
    return value


def parse_genres(values):
    """Validated, deduplicated, in the order the reader ticked them."""
    genres = []
    for value in values:
        genre = parse_genre(value)
        if genre not in genres:
            genres.append(genre)
    return genres


def split_genres(stored) -> list[str]:
    return [genre for genre in str(stored or "").split(",") if genre]


def parse_birth_year(value):
    try:
        year = int(str(value or "").strip())
    except ValueError:
        raise ValueError("Укажите год рождения числом, например 2001.") from None
    current = time.gmtime().tm_year
    if not 1900 <= year <= current:
        raise ValueError(f"Год рождения должен быть между 1900 и {current}.")
    return year


def is_adult(birth_year) -> bool:
    """Year granularity, and an unknown year counts as a minor: 18+ texts stay hidden by default."""
    return birth_year is not None and time.gmtime().tm_year - int(birth_year) >= 18


def apply_level(conn, user_id, level, *, event="set_level", reset=False):
    """Keep resumed ordinary books aligned; isolated practice stays independent."""
    now = int(time.time())
    conn.execute("INSERT OR IGNORE INTO user_state(user_id,updated_at) VALUES(?,?)", (user_id, now))
    assignments = "level=?"
    if reset:
        assignments += ",rate_concrete=.5,rate_gist=.5,rate_grammar=.5,attempts_concrete=0,attempts_gist=0,attempts_grammar=0"
    conn.execute(f"UPDATE user_state SET {assignments},updated_at=? WHERE user_id=?", (level, now, user_id))
    conn.execute(f"UPDATE reading_sessions SET {assignments} WHERE user_id=? AND isolated=0", (level, user_id))
    conn.execute("""DELETE FROM adaptations WHERE user_id=? AND doc_id IN
        (SELECT doc_id FROM reading_sessions WHERE user_id=? AND isolated=0)""", (user_id, user_id))
    conn.execute("INSERT INTO progress_events(user_id,event,ts) VALUES(?,?,?)", (user_id, event, now))
    conn.execute("UPDATE users SET placement_completed=? WHERE id=?", (int(not reset), user_id))
