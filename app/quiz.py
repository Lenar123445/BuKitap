"""Safe self-checks: grammar from rules, comprehension from vetted questions."""

from __future__ import annotations

import asyncio
import json
import math
import random
import re
import time
from typing import Any

from . import analyze, morph
from .adapt import _tokens, embedding_vectors
from .db import get_db
from .llm.factory import get_provider
from .llm.prompts import prompt


QUIZ_SCHEMA = {
    "type": "object", "required": ["questions"], "additionalProperties": False,
    "properties": {"questions": {"type": "array", "minItems": 2, "maxItems": 2, "items": {
        "type": "object", "required": ["axis", "prompt", "options", "correct_id", "explanation"],
        "additionalProperties": False, "properties": {
            "axis": {"type": "string", "enum": ["concrete", "gist"]},
            "prompt": {"type": "string"}, "explanation": {"type": "string"},
            "correct_id": {"type": "string", "enum": list("abcd")},
            "options": {"type": "array", "minItems": 4, "maxItems": 4, "items": {
                "type": "object", "required": ["id", "text"], "additionalProperties": False,
                "properties": {"id": {"type": "string", "enum": list("abcd")}, "text": {"type": "string"}}
            }}
        }
    }}}
}


def public_questions(questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Never send the answer key or an explanation which gives the answer away."""
    return [{key: q[key] for key in ("id", "axis", "prompt", "options") if key in q} for q in questions]


def _load_questions(conn, doc_id: int, page_no: int) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM quiz_questions WHERE doc_id = ? AND page_no = ? ORDER BY id", (doc_id, page_no))
    result = []
    for row in rows:
        question = dict(row)
        question["options"] = json.loads(question["options"])
        result.append(question)
    return result


def load_questions(doc_id: int, page_no: int) -> list[dict[str, Any]]:
    with get_db() as conn:
        return _load_questions(conn, doc_id, page_no)


def _store_questions(doc_id: int, page_no: int, questions: list[dict]) -> list[dict]:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = _load_questions(conn, doc_id, page_no)
        axes = {q["axis"] for q in existing}
        for question in questions:
            if question["axis"] in axes:
                continue
            conn.execute("INSERT INTO quiz_questions (doc_id,page_no,axis,prompt,options,correct_id,explanation,generated_by,created_at) "
                         "VALUES (?,?,?,?,?,?,?,?,?)", (doc_id, page_no, question["axis"], question["prompt"],
                          json.dumps(question["options"], ensure_ascii=False), question["correct_id"],
                          question["explanation"], question["generated_by"], int(time.time())))
            axes.add(question["axis"])
        return _load_questions(conn, doc_id, page_no)


def grammar_question(analysis: dict[str, Any]) -> dict[str, Any] | None:
    with get_db() as conn:
        rules = {row["tag"]: dict(row) for row in conn.execute("SELECT * FROM morph_rules")}
    category_prompts = {
        "число": "«{word}» сүзенең санын билгеләгез.",
        "падеж": "«{word}» сүзенең килешен билгеләгез.",
        "время": "«{word}» фигыленең заманын билгеләгез.",
    }
    priority = ("<pl>", "<loc>", "<dat>", "<abl>", "<acc>", "<gen>", "<past>", "<pres>", "<sg>", "<nom>")
    tokens = [t for t in _tokens(analysis) if not t.get("unknown") and not t.get("ambiguous")]
    for tag in priority:
        rule = rules.get(tag)
        if not rule or rule.get("category") not in category_prompts or not rule.get("explanation_ru"):
            continue
        for token in tokens:
            if tag not in token.get("tags", []):
                continue
            category = rule["category"]
            same_category = [t for t in token["tags"] if t in rules and rules[t]["category"] == category]
            if len(same_category) != 1:
                continue
            distractors = [r for t, r in sorted(rules.items()) if t != tag and r["category"] == category
                           and r.get("title_tt") and r["title_tt"] != rule.get("title_tt")]
            if not distractors or not rule.get("title_tt"):
                continue
            options = [{"id": "a", "text": rule["title_tt"]}]
            options.extend({"id": chr(98 + i), "text": d["title_tt"]} for i, d in enumerate(distractors[:3]))
            random.SystemRandom().shuffle(options)
            explanation = rule["explanation_ru"]
            if rule.get("example_tt"):
                explanation += f" Пример: {rule['example_tt']}"
                if rule.get("example_ru"):
                    explanation += f" — {rule['example_ru']}"
                explanation += "."
            return {"axis": "grammar", "prompt": category_prompts[category].format(word=token["surface"]),
                    "options": options, "correct_id": "a", "explanation": explanation, "generated_by": "rules"}
    return None


def _normalize(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def _occurs(sequence: list[str], haystack: list[str]) -> bool:
    return bool(sequence) and any(haystack[start:start + len(sequence)] == sequence for start in range(len(haystack) - len(sequence) + 1))


def validate_question(question: Any, page_analysis: dict[str, Any]) -> dict[str, Any] | None:
    """Reject unverifiable model questions instead of guessing their correctness."""
    if not isinstance(question, dict) or question.get("axis") not in ("concrete", "gist"):
        return None
    options = question.get("options")
    if not isinstance(options, list) or len(options) != 4:
        return None
    if not all(isinstance(o, dict) and isinstance(o.get("text"), str) and isinstance(o.get("id"), str)
               and o["id"] and o["text"].strip() for o in options):
        return None
    ids = [o["id"] for o in options]
    if len(set(ids)) != 4 or question.get("correct_id") not in ids:
        return None
    if len({_normalize(o["text"]) for o in options}) != 4:
        return None
    if not isinstance(question.get("prompt"), str) or not question["prompt"].strip():
        return None
    if not isinstance(question.get("explanation"), str) or not question["explanation"].strip():
        return None
    texts = [o["text"].strip() for o in options]
    correct_idx = ids.index(question["correct_id"])
    if question["axis"] == "concrete":
        # One morphology process for all four options; offsets recover their boundaries.
        joined = "\n".join(texts)
        option_tokens = morph.analyze(joined)
        sequences, cursor = [], 0
        for text in texts:
            sequences.append([(t.lemma or t.surface).casefold() for t in option_tokens if cursor <= t.start < cursor + len(text)])
            cursor += len(text) + 1
        page_tokens = _tokens(page_analysis)
        page_lemmas = [(t.get("lemma") or t["surface"]).casefold() for t in page_tokens]
        occurrences = [_occurs(seq, page_lemmas) for seq in sequences]
        if not occurrences[correct_idx] or any(present for idx, present in enumerate(occurrences) if idx != correct_idx):
            return None
        explanation = None
        for paragraph in page_analysis.get("paragraphs", []):
            for sentence in paragraph.get("sentences", []):
                sentence_lemmas = [(t.get("lemma") or t["surface"]).casefold() for t in page_tokens
                                  if sentence["start"] <= t["start"] < sentence["end"]]
                if _occurs(sequences[correct_idx], sentence_lemmas):
                    explanation = f"Ответ есть в тексте: «{sentence['text']}»"
                    break
            if explanation:
                break
        if not explanation:
            return None
    else:
        explanation = question["explanation"].strip()
    vectors = embedding_vectors(texts)
    if vectors is None:
        return None
    for idx, vector in enumerate(vectors):
        if idx == correct_idx:
            continue
        cosine = sum(float(a) * float(b) for a, b in zip(vectors[correct_idx], vector))
        if not math.isfinite(cosine) or cosine >= 0.9:
            return None
    shuffled = [{"id": o["id"], "text": o["text"].strip()} for o in options]
    random.SystemRandom().shuffle(shuffled)
    return {"axis": question["axis"], "prompt": question["prompt"].strip(), "options": shuffled,
            "correct_id": question["correct_id"], "explanation": explanation, "generated_by": "llm"}


async def ensure_questions(doc_id: int, page_no: int) -> list[dict[str, Any]]:
    with get_db() as conn:
        existing = _load_questions(conn, doc_id, page_no)
        page = conn.execute("SELECT raw_text FROM pages WHERE doc_id = ? AND page_no = ?", (doc_id, page_no)).fetchone()
    if page is None:
        raise ValueError("Страница не найдена")
    existing_axes = {q["axis"] for q in existing}
    if existing_axes == {"concrete", "gist", "grammar"}:
        return existing
    analysis = await asyncio.to_thread(analyze.analyze_page, doc_id, page_no)
    new = []
    if "grammar" not in existing_axes:
        grammar = await asyncio.to_thread(grammar_question, analysis)
        if grammar:
            # Make the fast rules-based question available while the model is running.
            await asyncio.to_thread(_store_questions, doc_id, page_no, [grammar])
    if not {"concrete", "gist"}.issubset(existing_axes):
        system = prompt("quiz")
        try:
            async with asyncio.timeout(60):
                response = await get_provider().complete(system, f"ТЕКСТ: {page['raw_text']}", max_tokens=1024,
                                                         temperature=0.2, json_schema=QUIZ_SCHEMA)
                try:
                    payload = json.loads(response)
                except (ValueError, TypeError):
                    payload = {}
                candidates = payload.get("questions", []) if isinstance(payload, dict) else []
                if isinstance(candidates, list):
                    for candidate in candidates[:6]:
                        question = await asyncio.to_thread(validate_question, candidate, analysis)
                        if question and question["axis"] not in existing_axes and not any(q["axis"] == question["axis"] for q in new):
                            new.append(question)
        except TimeoutError:
            pass  # The deterministic grammar question remains available.
    return await asyncio.to_thread(_store_questions, doc_id, page_no, new)
