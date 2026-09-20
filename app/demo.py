"""Idempotent offline seed; no network calls or corpus downloads on startup."""
import json
import random
import time
from app.account_schema import DEFAULT_GENRE
from app.config import ROOT
from app.db import get_db

DEMO_GENRES = {"Китап белән бер көн": "everyday", "Урман сукмагы": "nature", "Әбинең бакчасы": "everyday"}


def _question_values(doc_id: int, number: int, question: dict, now: int) -> tuple:
    options = list(question["options"])
    random.Random(f"{doc_id}:{number}:{question['axis']}").shuffle(options)
    return (doc_id, number, question["axis"], question["prompt"], json.dumps(options, ensure_ascii=False),
            question["correct_id"], question["explanation"], "fixture", now)


def _insert_question(conn, doc_id: int, number: int, question: dict, now: int) -> None:
    conn.execute("""INSERT INTO quiz_questions
        (doc_id,page_no,axis,prompt,options,correct_id,explanation,generated_by,created_at,language)
        VALUES(?,?,?,?,?,?,?,?,?,'ru')""", _question_values(doc_id, number, question, now))


def _migrate_russian_questions(conn, books: list[dict], now: int) -> None:
    """Translate fixture rows in place so recorded answer IDs keep their meaning."""
    if conn.execute("SELECT 1 FROM app_meta WHERE key='demo_russian_v2'").fetchone():
        return
    for book in books:
        docs = conn.execute("SELECT id FROM documents WHERE is_demo=1 AND title=?", (book["title"],)).fetchall()
        for doc in docs:
            doc_id = doc["id"]
            actual_pages = [row["raw_text"] for row in conn.execute(
                "SELECT raw_text FROM pages WHERE doc_id=? ORDER BY page_no", (doc_id,))]
            if actual_pages != [page["text"] for page in book["pages"]]:
                continue
            # Only the bundled, unchanged stories receive this initial review.
            # Later admin moderation is preserved across application restarts.
            conn.execute("UPDATE documents SET content_rating='safe' WHERE id=?", (doc_id,))
            for number, page in enumerate(book["pages"], 1):
                for question in page["questions"]:
                    existing = conn.execute("""SELECT id,correct_id FROM quiz_questions
                        WHERE doc_id=? AND page_no=? AND axis=? AND generated_by='fixture' ORDER BY id LIMIT 1""",
                        (doc_id, number, question["axis"])).fetchone()
                    if existing and existing["correct_id"] == question["correct_id"]:
                        values = _question_values(doc_id, number, question, now)
                        conn.execute("""UPDATE quiz_questions SET prompt=?,options=?,explanation=?,language='ru'
                            WHERE id=?""", (values[3], values[4], values[6], existing["id"]))
                    else:
                        _insert_question(conn, doc_id, number, question, now)
    conn.execute("INSERT INTO app_meta VALUES('demo_russian_v2',?)", (str(now),))


def _assign_demo_genres(conn, books: list[dict], now: int) -> None:
    """One pass for rows seeded before genres existed; a later CLI change survives restarts."""
    if conn.execute("SELECT 1 FROM app_meta WHERE key='demo_genres_v1'").fetchone():
        return
    for book in books:
        conn.execute("UPDATE documents SET genre=? WHERE is_demo=1 AND title=?",
                     (DEMO_GENRES.get(book["title"], DEFAULT_GENRE), book["title"]))
    conn.execute("INSERT INTO app_meta VALUES('demo_genres_v1',?)", (str(now),))


def seed_demo() -> None:
    now = int(time.time())
    with get_db() as conn:
        rules = []
        for line in (ROOT / "data/morph_rules.tsv").read_text().splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            fields = line.split("\t")
            rules.append(tuple(fields + [""] * (9 - len(fields))))
        conn.executemany("INSERT OR IGNORE INTO morph_rules VALUES(?,?,?,?,?,?,?,?,?)", rules)
        lexicon = json.loads((ROOT / "fixtures/lexicon.json").read_text())
        conn.executemany("""INSERT OR IGNORE INTO lexicon
            (lemma,pos,level,translation_ru,freq_rank,source,updated_at) VALUES(?,?,?,?,?,?,?)""",
            [(x["lemma"],x["pos"],x["level"],x["translation_ru"],x["freq_rank"],x["source"],now) for x in lexicon])
        conn.execute("""UPDATE lexicon SET translation_ru='благодарность',level=2
            WHERE lemma='рәхмәт' AND pos='n' AND source='manual' AND translation_ru='спасибо'""")
        conn.execute("""INSERT OR IGNORE INTO simplify(hard_lemma,pos,simple_lemma,level_drop,confidence,verified)
            VALUES('гаять','adv','бик',3,0.7,0)""")
        books = json.loads((ROOT / "fixtures/demo_books.json").read_text())
        if conn.execute("SELECT 1 FROM app_meta WHERE key='demo_seed_v1'").fetchone():
            _migrate_russian_questions(conn, books, now)
            _assign_demo_genres(conn, books, now)
            return
        for book in books:
            existing = conn.execute("SELECT id FROM documents WHERE is_demo=1 AND title=?", (book["title"],)).fetchone()
            if existing:
                continue
            doc_id = conn.execute("""INSERT INTO documents(title,description,source_type,page_count,is_demo,created_at,content_rating,genre)
                VALUES(?,?,'text',?,1,?,'safe',?)""", (book["title"],book["description"],len(book["pages"]),now,
                                                    DEMO_GENRES.get(book["title"], DEFAULT_GENRE))).lastrowid
            for number, page in enumerate(book["pages"], 1):
                conn.execute("INSERT INTO pages VALUES(?,?,?)", (doc_id,number,page["text"]))
                for question in page["questions"]:
                    _insert_question(conn, doc_id, number, question, now)
        conn.execute("INSERT INTO app_meta VALUES('demo_seed_v1',?)", (str(now),))
        _migrate_russian_questions(conn, books, now)
        _assign_demo_genres(conn, books, now)
