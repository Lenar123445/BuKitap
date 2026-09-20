"""Exact, batched dictionary lookups. No generated translations or levels."""

from __future__ import annotations

import json
from collections.abc import Iterable

from app.db import get_db


def _pairs(pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    return list(dict.fromkeys((lemma, pos) for lemma, pos in pairs if lemma and pos))


def lookup_many(pairs: Iterable[tuple[str, str]]) -> dict[tuple[str, str], dict]:
    keys = _pairs(pairs)
    if not keys:
        return {}
    # A single JSON parameter avoids SQLite's bind-variable limit for long pages.
    with get_db() as db:
        rows = db.execute(
            """SELECT * FROM lexicon WHERE (lemma, pos) IN
               (SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]')
                FROM json_each(?))""",
            (json.dumps(keys, ensure_ascii=False),),
        ).fetchall()
    return {(row["lemma"], row["pos"]): dict(row) for row in rows}


def lookup(lemma: str, pos: str) -> dict | None:
    return lookup_many([(lemma, pos)]).get((lemma, pos))


def simplifications(pairs: Iterable[tuple[str, str]], *, synonyms_only: bool = False) -> dict[tuple[str, str], dict]:
    """Return only reviewed simplifications.

    The primary model is many complex lexicon rows -> one A1/A2 row in
    ``simple_words``.  Legacy ``simplify`` rows remain a compatibility fallback,
    but unreviewed candidates are never sent to the LLM as safe substitutions.
    ``synonyms_only`` is the stricter adaptation path: it excludes broader terms
    and requires an actual lower-level A1/A2 target of the same part of speech.
    """
    keys = _pairs(pairs)
    if not keys:
        return {}
    payload = json.dumps(keys, ensure_ascii=False)
    with get_db() as db:
        rows = db.execute(
            """SELECT l.lemma AS hard_lemma, l.pos, s.lemma AS simple_lemma,
                      l.level - s.level AS level_drop, 1.0 AS confidence, 1 AS verified,
                      l.mapping_relation AS relation
               FROM lexicon l
               JOIN simple_words s ON s.id = l.simple_word_id
               WHERE l.mapping_status = 'approved'
                 AND (? = 0 OR (l.mapping_relation = 'synonym' AND s.pos = l.pos
                                AND s.level IN (1,2) AND s.level < l.level AND s.lemma != l.lemma
                                AND EXISTS (SELECT 1 FROM lexicon target
                                            WHERE target.lemma = s.lemma AND target.pos = s.pos
                                              AND target.level = s.level)))
                 AND (l.lemma, l.pos) IN
                   (SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]')
                    FROM json_each(?))
               ORDER BY l.level - s.level DESC, s.level, s.lemma""",
            (int(synonyms_only), payload),
        ).fetchall()
        legacy = db.execute(
            """SELECT hard_lemma, pos, simple_lemma, level_drop, confidence, verified,
                      'legacy' AS relation
               FROM simplify
               WHERE verified = 1 AND ? = 0
                 AND (hard_lemma, pos) IN
                   (SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]')
                    FROM json_each(?))
               ORDER BY confidence DESC, level_drop DESC, simple_lemma""",
            (int(synonyms_only), payload),
        ).fetchall()
    result = {}
    for row in [*rows, *legacy]:
        result.setdefault((row["hard_lemma"], row["pos"]), dict(row))
    return result
