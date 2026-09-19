"""Idempotent offline seed; no network calls or corpus downloads on startup."""
import json
import random
import time
from app.config import ROOT
from app.db import get_db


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
        if conn.execute("SELECT 1 FROM app_meta WHERE key='demo_seed_v1'").fetchone():
            return
        books = json.loads((ROOT / "fixtures/demo_books.json").read_text())
        for book in books:
            existing = conn.execute("SELECT id FROM documents WHERE is_demo=1 AND title=?", (book["title"],)).fetchone()
            if existing:
                continue
            doc_id = conn.execute("""INSERT INTO documents(title,description,source_type,page_count,is_demo,created_at)
                VALUES(?,?,'text',?,1,?)""", (book["title"],book["description"],len(book["pages"]),now)).lastrowid
            for number, page in enumerate(book["pages"], 1):
                conn.execute("INSERT INTO pages VALUES(?,?,?)", (doc_id,number,page["text"]))
                for question in page["questions"]:
                    options = list(question["options"])
                    random.Random(f"{doc_id}:{number}:{question['axis']}").shuffle(options)
                    conn.execute("""INSERT INTO quiz_questions
                        (doc_id,page_no,axis,prompt,options,correct_id,explanation,generated_by,created_at)
                        VALUES(?,?,?,?,?,?,?,?,?)""", (doc_id,number,question["axis"],question["prompt"],
                        json.dumps(options,ensure_ascii=False),question["correct_id"],question["explanation"],"fixture",now))
        conn.execute("INSERT INTO app_meta VALUES('demo_seed_v1',?)", (str(now),))
