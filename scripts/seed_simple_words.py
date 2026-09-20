#!/usr/bin/env python3
"""Fill the simple-word layer: A1/A2 targets, many-to-one links from harder lemmas, and simplify pairs.

Two sources, kept apart in the data:
  * data/seeds/simple-groups.json — editorial groups (табурет, кресло → урындык). Linked as `approved`.
  * lexicon rows that share a Russian gloss and part of speech with a simple word — linked as
    `candidate` with lower confidence, for a native speaker to confirm later.
Nothing here is marked verified: that flag is reserved for human review.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.db import get_db, init_db  # noqa: E402

SEED = ROOT / "data/seeds/simple-groups.json"
AUTO_SEED = ROOT / "data/seeds/simple-auto-approved.json"
SOURCE = "simple-groups.json"
MIRROR_SOURCE = "lexicon-level"


def populate_simple_words() -> int:
    """Mirror every current A1/A2 lexicon row into simple_words without changing lexicon review metadata."""
    init_db()
    with get_db() as conn:
        rows = conn.execute(
            """SELECT lemma,pos,level,translation_ru
               FROM lexicon
               WHERE level IN (1,2)
               ORDER BY level, COALESCE(freq_rank, 2147483647), lemma, pos"""
        ).fetchall()
        for row in rows:
            conn.execute(
                """INSERT INTO simple_words(lemma,pos,level,translation_ru,source) VALUES(?,?,?,?,?)
                   ON CONFLICT(lemma,pos) DO UPDATE SET
                     level=excluded.level,
                     translation_ru=COALESCE(excluded.translation_ru, simple_words.translation_ru),
                     source=CASE
                       WHEN simple_words.source='simple-groups.json' THEN simple_words.source
                       ELSE excluded.source
                     END""",
                (row["lemma"], row["pos"], row["level"], row["translation_ru"], MIRROR_SOURCE),
            )
    return len(rows)


def upsert_simple(conn, lemma: str, pos: str, level: int, translation: str | None) -> int:
    conn.execute("""INSERT INTO simple_words(lemma,pos,level,translation_ru,source) VALUES(?,?,?,?,?)
                    ON CONFLICT(lemma,pos) DO UPDATE SET level=excluded.level,
                    translation_ru=COALESCE(excluded.translation_ru, simple_words.translation_ru)""",
                 (lemma, pos, level, translation, SOURCE))
    row = conn.execute("SELECT id FROM simple_words WHERE lemma=? AND pos=?", (lemma, pos)).fetchone()
    now = int(time.time())
    # The simple word itself is A1/A2 by definition; keep the lexicon in step so gate 7 sees the drop.
    conn.execute("""INSERT INTO lexicon(lemma,pos,level,translation_ru,source,updated_at,level_source,level_reviewed)
                    VALUES(?,?,?,?,?,?,'editorial',1)
                    ON CONFLICT(lemma,pos) DO UPDATE SET level=excluded.level,
                    translation_ru=COALESCE(lexicon.translation_ru, excluded.translation_ru),
                    level_source='editorial', level_reviewed=1, updated_at=excluded.updated_at""",
                 (lemma, pos, level, translation, SOURCE, now))
    return row["id"]


def link(conn, hard: str, pos: str, hard_level: int, simple_id: int, simple: str, simple_level: int,
         *, status: str, relation: str, confidence: float, mapping_source: str = "editorial") -> bool:
    """Only a human decision counts as review: an automatic approval links the words but claims nothing."""
    if conn.execute("SELECT 1 FROM lexicon WHERE lemma=? AND pos=?", (hard, pos)).fetchone() is None:
        return False
    reviewed = status == "approved" and mapping_source in {"editorial", "cli"}
    conn.execute("""UPDATE lexicon SET level=CASE WHEN level_reviewed=1 AND ?='candidate' THEN level ELSE ? END,
                    simple_word_id=?, mapping_status=?, mapping_relation=?, mapping_source=?,
                    level_source=CASE WHEN ? THEN 'editorial' ELSE level_source END,
                    level_reviewed=CASE WHEN ? THEN 1 ELSE level_reviewed END, updated_at=?
                    WHERE lemma=? AND pos=?""",
                 (status, hard_level, simple_id, status, relation, mapping_source,
                  int(reviewed), int(reviewed), int(time.time()), hard, pos))
    conn.execute("""INSERT INTO simplify(hard_lemma,pos,simple_lemma,level_drop,confidence,verified) VALUES(?,?,?,?,?,0)
                    ON CONFLICT(hard_lemma,pos,simple_lemma) DO UPDATE SET level_drop=excluded.level_drop,
                    confidence=MAX(simplify.confidence, excluded.confidence)""",
                 (hard, pos, simple, max(1, hard_level - simple_level), confidence))
    return True


def seed_editorial(conn, data: dict) -> tuple[int, int, list[str]]:
    words, links, skipped = 0, 0, []
    for lemma, pos, level, translation in data.get("basic", []):
        upsert_simple(conn, lemma, pos, level, translation)
        words += 1
    for group in data.get("groups", []):
        simple_id = upsert_simple(conn, group["simple"], group["pos"], group["level"], group.get("ru"))
        words += 1
        for hard, hard_level in group.get("hard", []):
            if " " in hard:
                skipped.append(hard)  # multiword expressions are not lexicon keys yet
                continue
            if link(conn, hard, group["pos"], hard_level, simple_id, group["simple"], group["level"],
                    status="approved", relation=group.get("relation", "synonym"), confidence=0.9):
                links += 1
            else:
                skipped.append(hard)
    return words, links, skipped


SENSE_SPLIT = re.compile(r"[;,/]")
TATAR_TO_RUSSIAN = str.maketrans("әөүҗңһ", "аоужнх")


def _senses(gloss: str) -> list[str]:
    """A dictionary gloss carries several senses («идти; пойти»); a machine one usually carries one."""
    return [part.strip().casefold() for part in SENSE_SPLIT.split(gloss or "") if len(part.strip()) > 1]


def _usable_gloss(lemma: str, gloss: str | None) -> bool:
    """A translation that merely repeats or transliterates the Tatar word proves no synonymy."""
    value = (gloss or "").strip().casefold()
    return len(value) > 1 and value not in {lemma.casefold(), lemma.casefold().translate(TATAR_TO_RUSSIAN)}


def candidate_pairs(conn) -> list[dict]:
    """Harder lemma and simple word that share a Russian sense: a candidate, never an approval.

    The hard side must have a single sense, so that a link cannot be built on one meaning of a
    polysemous word; the simple side may list several, because a dictionary entry usually does.
    """
    simple = {}
    for row in conn.execute("""SELECT id,lemma,pos,level,translation_ru FROM simple_words
                               WHERE translation_ru IS NOT NULL AND level <= 2
                               ORDER BY level, lemma"""):
        if not _usable_gloss(row["lemma"], row["translation_ru"]):
            continue
        for sense in _senses(row["translation_ru"]):
            simple.setdefault((row["pos"], sense), row)
    pairs = []
    for row in conn.execute("""SELECT lemma,pos,level,translation_ru FROM lexicon
                               WHERE simple_word_id IS NULL AND level >= 3
                                 AND pos IN ('n','adj','adv','v') AND translation_ru IS NOT NULL
                               ORDER BY level DESC, lemma"""):
        senses = _senses(row["translation_ru"])
        if len(senses) != 1 or not _usable_gloss(row["lemma"], row["translation_ru"]):
            continue
        target = simple.get((row["pos"], senses[0]))
        if target is None or target["lemma"] == row["lemma"] or row["level"] - target["level"] < 1:
            continue
        pairs.append({"hard": row["lemma"], "pos": row["pos"], "hard_level": row["level"],
                      "simple_id": target["id"], "simple": target["lemma"], "simple_level": target["level"],
                      "gloss": senses[0]})
    return pairs


def seed_candidates(conn) -> int:
    created = 0
    for pair in candidate_pairs(conn):
        if link(conn, pair["hard"], pair["pos"], pair["hard_level"], pair["simple_id"], pair["simple"],
                pair["simple_level"], status="candidate", relation="synonym", confidence=0.5,
                mapping_source="gloss-match"):
            created += 1
    return created


def import_auto_approved(conn) -> int:
    """Replay the LaBSE-approved links on a machine without the embedding model."""
    if not AUTO_SEED.exists():
        return 0
    payload = json.loads(AUTO_SEED.read_text(encoding="utf-8"))
    count = 0
    for item in payload.get("links", []):
        row = conn.execute("SELECT id,level FROM simple_words WHERE lemma=? AND pos=?",
                           (item["simple"], item["pos"])).fetchone()
        if row is None:
            continue
        if link(conn, item["hard"], item["pos"], item["hard_level"], row["id"], item["simple"],
                row["level"], status="approved", relation=item.get("relation", "synonym"),
                confidence=float(item.get("similarity", 0.8)), mapping_source="auto-labse"):
            count += 1
    return count


def generate_candidates() -> int:
    """Create review-only M:1 candidates from exact Russian-gloss matches."""
    init_db()
    # Keep this command safe to run on a fresh database: targets must exist first.
    populate_simple_words()
    with get_db() as conn:
        return seed_candidates(conn)


def main() -> int:
    init_db()

    if "--candidates" in sys.argv[1:]:
        candidates = generate_candidates()
        with get_db() as conn:
            totals = conn.execute(
                """SELECT (SELECT COUNT(*) FROM simple_words) AS simple,
                          (SELECT COUNT(*) FROM lexicon WHERE simple_word_id IS NOT NULL) AS linked,
                          (SELECT COUNT(*) FROM simplify) AS pairs"""
            ).fetchone()
        print(f"[simple] простых A1/A2 слов: {totals['simple']}")
        print(f"[simple] кандидатов по общему переводу: {candidates}")
        print(f"[simple] леммы со ссылкой на простое слово: {totals['linked']}; пар в simplify: {totals['pairs']}")
        return 0

    mirrored = populate_simple_words()
    data = json.loads(SEED.read_text(encoding="utf-8"))
    with get_db() as conn:
        words, links, skipped = seed_editorial(conn, data)
        auto = import_auto_approved(conn)
        # Multiword expressions (дәү әни, игътибар белән) have no corpus frequency and sat at C2 by default,
        # which made every idiom the "hardest" word on the page. B1 is the editorial default until reviewed.
        phrases = conn.execute(
            """UPDATE lexicon SET level=3, level_source='mwe-default', updated_at=?
               WHERE lemma LIKE '% %' AND level_source='frequency-estimate'""",
            (int(time.time()),),
        ).rowcount
        totals = conn.execute(
            """SELECT (SELECT COUNT(*) FROM simple_words) AS simple,
                      (SELECT COUNT(*) FROM lexicon WHERE simple_word_id IS NOT NULL) AS linked,
                      (SELECT COUNT(*) FROM simplify) AS pairs"""
        ).fetchone()
    print(f"[simple] A1/A2 из lexicon: {mirrored}; редакторских простых слов: {words}; всего {totals['simple']}")
    print(f"[simple] редакторских связей: {links}; подтверждённых по LaBSE из сида: {auto}")
    print(f"[simple] леммы со ссылкой на простое слово: {totals['linked']}; пар в simplify: {totals['pairs']}")
    print(f"[simple] устойчивых выражений переведено с C2 на B1 по умолчанию: {phrases}")
    if skipped:
        print(f"[simple] пропущено (нет в lexicon или многословные): {', '.join(skipped)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
