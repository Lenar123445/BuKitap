"""Page analysis with original-text offsets and a persistent, versioned cache."""

from __future__ import annotations

import json
import re
import statistics
import time
from collections import Counter
from dataclasses import asdict

from app import lexicon, morph
from app.db import get_db, language_revision

ANALYSIS_VERSION = 1
PARAGRAPH_RE = re.compile(r"\S.*?(?=\r?\n[ \t]*\r?\n|\Z)", re.DOTALL)
SENTENCE_RE = re.compile(r"[^.!?…]+(?:[.!?…]+[\"»”']*|$)")


def _build_analysis(text: str, tokens, morphology_status: dict) -> dict:
    pairs = [(token.lemma, token.pos) for token in tokens if not token.unknown]
    entries = lexicon.lookup_many(pairs)
    replacements = lexicon.simplifications(pairs)
    serialized = []
    for token in tokens:
        item = asdict(token)
        entry = entries.get((token.lemma, token.pos), {})
        item.update(
            level=entry.get("level"), translation_ru=entry.get("translation_ru"),
            simple=replacements.get((token.lemma, token.pos), {}).get("simple_lemma"),
        )
        serialized.append(item)
    paragraphs = []
    token_cursor = 0
    for match in PARAGRAPH_RE.finditer(text):
        start = match.start()
        paragraph = match.group().rstrip()
        end = start + len(paragraph)
        sentences = []
        for sentence in SENTENCE_RE.finditer(paragraph):
            raw = sentence.group()
            leading = len(raw) - len(raw.lstrip())
            trailing = len(raw.rstrip())
            if trailing <= leading:
                continue
            sentence_start, sentence_end = start + sentence.start() + leading, start + sentence.start() + trailing
            sentences.append({"start": sentence_start, "end": sentence_end, "text": text[sentence_start:sentence_end]})
        # Morphology returns tokens in source order. Advance once through them
        # instead of rescanning the entire page for every paragraph.
        paragraph_tokens = []
        while token_cursor < len(serialized) and serialized[token_cursor]["start"] < end:
            token = serialized[token_cursor]
            if start <= token["start"] and token["end"] <= end:
                paragraph_tokens.append(token)
            token_cursor += 1
        paragraphs.append({
            "idx": len(paragraphs), "start": start, "end": end, "text": paragraph,
            "sentences": sentences,
            "tokens": paragraph_tokens,
        })
    levels = [token["level"] for token in serialized if token["level"] is not None]
    return {
        "version": ANALYSIS_VERSION, "text": text, "paragraphs": paragraphs, "tokens": serialized,
        "stats": {
            "level_hist": dict(sorted(Counter(str(level) for level in levels).items())),
            "median_level": statistics.median(levels) if levels else None,
            "unknown_rate": sum(token.unknown for token in tokens) / len(tokens) if tokens else 0.0,
            "token_count": len(tokens), "dictionary_count": len(levels),
        },
        "morphology": morphology_status,
    }


def analyze_text(text: str) -> dict:
    tokens = morph.analyze(text)
    return _build_analysis(text, tokens, morph.status())


def analyze_text_apertium(text: str) -> dict:
    """Deterministic analysis for validation; does not change UI provider status."""
    tokens = morph.analyze_apertium(text)
    status = {**morph.status(), "available": True, "mode": "apertium", "last_error": None,
              "message": "Морфологический анализ для валидации: локальный Apertium."}
    return _build_analysis(text, tokens, status)


def analyze_page(doc_id: int, page_no: int) -> dict:
    revision = language_revision()
    with get_db() as db:
        row = db.execute("SELECT raw_text FROM pages WHERE doc_id=? AND page_no=?", (doc_id, page_no)).fetchone()
        if row is None:
            raise ValueError("Страница не найдена.")
        text = row["raw_text"] or ""
        cached = db.execute("SELECT payload FROM page_analysis WHERE doc_id=? AND page_no=?", (doc_id, page_no)).fetchone()
    if cached:
        try:
            payload = json.loads(cached["payload"])
            if (isinstance(payload, dict)
                    and payload.get("version") == ANALYSIS_VERSION and payload.get("text") == text
                    and payload.get("language_revision") == revision
                    and isinstance(payload.get("morphology"), dict)
                    and payload.get("morphology", {}).get("mode") == morph.status()["mode"]):
                return payload
        except (TypeError, ValueError):
            pass
    payload = analyze_text(text)
    payload["language_revision"] = revision
    with get_db() as db:
        db.execute(
            # Analysis runs outside a transaction. Do not recreate a deleted
            # document's cache or overwrite a newer page's analysis on completion.
            """INSERT INTO page_analysis(doc_id,page_no,payload,ts)
               SELECT doc_id,page_no,?,? FROM pages
               WHERE doc_id=? AND page_no=? AND COALESCE(raw_text,'')=?
               ON CONFLICT(doc_id,page_no) DO UPDATE SET payload=excluded.payload,ts=excluded.ts""",
            (json.dumps(payload, ensure_ascii=False), int(time.time()), doc_id, page_no, text),
        )
    return payload
