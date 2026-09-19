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


def simplifications(pairs: Iterable[tuple[str, str]]) -> dict[tuple[str, str], dict]:
    keys = _pairs(pairs)
    if not keys:
        return {}
    with get_db() as db:
        rows = db.execute(
            """SELECT * FROM simplify WHERE (hard_lemma, pos) IN
               (SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]')
                FROM json_each(?))
               ORDER BY verified DESC, confidence DESC, level_drop DESC, simple_lemma""",
            (json.dumps(keys, ensure_ascii=False),),
        ).fetchall()
    result = {}
    for row in rows:
        result.setdefault((row["hard_lemma"], row["pos"]), dict(row))
    return result
