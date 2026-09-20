"""Safe self-checks: grammar from rules, comprehension from vetted questions."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
import time
from typing import Any

from . import analyze
from .adapt import _tokens, embedding_vectors
from .db import get_db
from .llm.factory import get_provider
from .llm.prompts import prompt


logger = logging.getLogger("kitapbu")
QUIZ_GENERATION_TIMEOUT = 100  # two model attempts must still fit the reader's wait

QUIZ_SCHEMA = {
    "type": "object", "required": ["questions"], "additionalProperties": False,
    "properties": {"questions": {"type": "array", "minItems": 2, "maxItems": 2, "items": {
        "type": "object", "required": ["axis", "prompt", "options", "correct_id", "explanation", "evidence_quote", "answer_quote"],
        "additionalProperties": False, "properties": {
            "axis": {"type": "string", "enum": ["concrete", "gist"]},
            "prompt": {"type": "string"}, "explanation": {"type": "string"},
            "evidence_quote": {"type": "string"}, "answer_quote": {"type": "string"},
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
    rows = conn.execute("SELECT * FROM quiz_questions WHERE doc_id = ? AND page_no = ? AND language='ru' ORDER BY id", (doc_id, page_no))
    result = []
    for row in rows:
        question = dict(row)
        question["options"] = json.loads(question["options"])
        result.append(question)
    return result


def load_questions(doc_id: int, page_no: int) -> list[dict[str, Any]]:
    with get_db() as conn:
        return _load_questions(conn, doc_id, page_no)


def _store_questions(doc_id: int, page_no: int, questions: list[dict], source_text: str) -> list[dict]:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Generation may finish after the owner deleted the document, or after scripts/repaginate.py
        # renumbered the pages — then this page number holds different text and these questions are
        # about a page that no longer exists. These legacy tables have no document foreign key, so
        # both are checked under the write lock, as adaptations already do.
        if conn.execute("""SELECT 1 FROM pages p JOIN documents d ON d.id=p.doc_id
            WHERE p.doc_id=? AND p.page_no=? AND COALESCE(p.raw_text,'')=?""",
            (doc_id, page_no, source_text)).fetchone() is None:
            return []
        existing = _load_questions(conn, doc_id, page_no)
        axes = {q["axis"] for q in existing}
        for question in questions:
            if question["axis"] in axes:
                continue
            conn.execute("INSERT INTO quiz_questions (doc_id,page_no,axis,prompt,options,correct_id,explanation,generated_by,created_at,language) "
                         "VALUES (?,?,?,?,?,?,?,?,?,'ru')", (doc_id, page_no, question["axis"], question["prompt"],
                          json.dumps(question["options"], ensure_ascii=False), question["correct_id"],
                          question["explanation"], question["generated_by"], int(time.time())))
            axes.add(question["axis"])
        return _load_questions(conn, doc_id, page_no)


def grammar_question(analysis: dict[str, Any]) -> dict[str, Any] | None:
    with get_db() as conn:
        rules = {row["tag"]: dict(row) for row in conn.execute("SELECT * FROM morph_rules")}
    category_prompts = {
        "число": "В каком числе стоит слово «{word}»?",
        "падеж": "В каком падеже стоит слово «{word}»?",
        "время": "Какое время выражает глагол «{word}»?",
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
                           and r.get("title_ru") and r["title_ru"] != rule.get("title_ru")]
            if not distractors or not rule.get("title_ru"):
                continue
            options = [{"id": "a", "text": rule["title_ru"]}]
            options.extend({"id": chr(98 + i), "text": d["title_ru"]} for i, d in enumerate(distractors[:3]))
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


def _russian_text(text: str, *, source: str = "", number_allowed: bool = False) -> bool:
    """Reject obvious wrong-language output; allow exact Tatar source quotations.

    Cyrillic alone cannot prove the language of a short answer. This check works
    alongside Russian-only instructions and cross-lingual answer grounding.
    """
    for quote in re.findall(r"«([^»]+)»", text):
        if quote in source:
            text = text.replace(f"«{quote}»", " ")
    letters = re.findall(r"[^\W\d_]", text, flags=re.UNICODE)
    if not letters:
        return number_allowed and bool(re.search(r"\d", text))
    return all("а" <= letter.casefold() <= "я" or letter.casefold() == "ё" for letter in letters)


def _cosine(left, right) -> float:
    if len(left) != len(right) or not len(left):
        return float("nan")
    numerator = sum(float(a) * float(b) for a, b in zip(left, right))
    denominator = math.sqrt(sum(float(a) ** 2 for a in left) * sum(float(b) ** 2 for b in right))
    return numerator / denominator if denominator else float("nan")


def _quote_pattern(quote: str) -> re.Pattern | None:
    """Verbatim up to typography: dashes, quotation marks and whitespace runs are interchangeable."""
    words = quote.split()
    if not words:
        return None
    pieces = []
    for word in words:
        pieces.append("".join("[-—–−]" if ch in "-—–−" else "[\"“”«»„]" if ch in "\"“”«»„" else re.escape(ch) for ch in word))
    return re.compile(r"\s+".join(pieces))


def _source_spans(quote: str, source: str) -> list[tuple[int, int]]:
    """Use literal source text, not a model-generated paraphrase presented as evidence.

    A verse copied with a space where the page has a line break, or a hyphen for a dash, is still a quote.
    """
    pattern = _quote_pattern(quote)
    if pattern is None:
        return []
    return [(match.start(), match.end()) for match in pattern.finditer(source)
            if (match.start() == 0 or not (source[match.start() - 1].isalnum() and quote[0].isalnum()))
            and (match.end() == len(source) or not (source[match.end()].isalnum() and quote[-1].isalnum()))]


def _dictionary_answers(answer_quote: str, page_analysis: dict[str, Any]) -> set[str]:
    """Only use a full single-token quote for an authoritative dictionary match."""
    words = re.findall(r"\w+", answer_quote, re.UNICODE)
    if len(words) != 1:
        return set()
    translations = set()
    for token in _tokens(page_analysis):
        if token.get("ambiguous") or token.get("unknown") or token.get("surface", "").casefold() != words[0].casefold():
            continue
        translation = token.get("translation_ru")
        if translation:
            translations.update(_normalize(item) for item in re.split(r"[;,/]", translation) if item.strip())
    return translations


def _check_question(question: Any, page_analysis: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Require literal source evidence and a semantically supported Russian answer.

    Evidence and translations reduce hallucinations; embeddings are a confidence
    filter, not a formal proof of a model's interpretation of the question.
    """
    if not isinstance(question, dict) or question.get("axis") not in ("concrete", "gist"):
        return None, "malformed question object"
    options = question.get("options")
    if not isinstance(options, list) or len(options) != 4:
        return None, "exactly four options are required"
    if not all(isinstance(o, dict) and isinstance(o.get("text"), str) and isinstance(o.get("id"), str)
               and o["id"] and o["text"].strip() for o in options):
        return None, "every option needs id and text"
    ids = [o["id"] for o in options]
    if set(ids) != set("abcd") or question.get("correct_id") not in ids:
        return None, "option ids must be a, b, c, d and correct_id one of them"
    if len({_normalize(o["text"]) for o in options}) != 4:
        return None, "options must be four different texts"
    if not isinstance(question.get("prompt"), str) or not 1 <= len(question["prompt"].strip()) <= 400:
        return None, "prompt missing or too long"
    if not isinstance(question.get("explanation"), str) or not 1 <= len(question["explanation"].strip()) <= 600:
        return None, "explanation missing or too long"
    source = page_analysis.get("text", "")
    evidence = question.get("evidence_quote")
    answer_quote = question.get("answer_quote")
    if (not isinstance(source, str) or not isinstance(evidence, str) or not evidence.strip()
            or not _source_spans(evidence, source) or len(evidence) > 800
            or not isinstance(answer_quote, str)):
        return None, "evidence_quote must be one sentence copied verbatim from the source"
    if not _russian_text(question["prompt"], source=source) or not _russian_text(question["explanation"], source=source):
        return None, "prompt and explanation must be in Russian, not Tatar"
    if not re.search(r"\b(кто|кого|кому|кем|что|чем|чего|где|куда|откуда|когда|почему|зачем|как|како\w*|сколько|о\s+чём|выберите|определите)\b",
                     question["prompt"].casefold()):
        return None, "prompt must be a Russian question (кто, что, где, почему, как…)"
    texts = [o["text"].strip() for o in options]
    if any(len(text) > 240 or not _russian_text(text, source=source, number_allowed=True) for text in texts):
        return None, "all four options must be in Russian, not Tatar"
    correct_idx = ids.index(question["correct_id"])
    if question["axis"] == "concrete":
        if not answer_quote.strip() or len(answer_quote) > 240 or not _source_spans(answer_quote, evidence):
            return None, "answer_quote must be a Tatar phrase copied from evidence_quote"
        support = answer_quote
    else:
        support = evidence
    vectors = embedding_vectors(texts + [support])
    if vectors is None or len(vectors) != 5:
        return None, "semantic check unavailable"
    similarities = [_cosine(vectors[4], vector) for vector in vectors[:4]]
    if not all(math.isfinite(value) for value in similarities):
        return None, "semantic check unavailable"
    dictionary_answers = _dictionary_answers(answer_quote, page_analysis) if question["axis"] == "concrete" else set()
    dictionary_matches = [idx for idx, value in enumerate(texts) if _normalize(value) in dictionary_answers]
    if dictionary_matches:
        if dictionary_matches != [correct_idx]:
            return None, "the correct option must be the translation of answer_quote"
    else:
        # Cross-lingual LaBSE puts a Russian summary of a Tatar sentence at 0.15–0.4 whatever its truth,
        # so for gist the embedding can only rank the options: the correct one must lead, and clearly.
        concrete = question["axis"] == "concrete"
        threshold, margin = (0.55, 0.06) if concrete else (0.15, 0.02)
        others = [value for idx, value in enumerate(similarities) if idx != correct_idx]
        if similarities[correct_idx] < threshold or similarities[correct_idx] - max(others) < margin:
            return None, "the correct option is not supported by the quote clearly better than the distractors"
    for idx, vector in enumerate(vectors[:4]):
        if idx == correct_idx:
            continue
        cosine = _cosine(vectors[correct_idx], vector)
        if not math.isfinite(cosine) or cosine >= 0.9:
            return None, "a distractor is too close in meaning to the correct option"
    shuffled = [{"id": o["id"], "text": o["text"].strip()} for o in options]
    random.SystemRandom().shuffle(shuffled)
    return {"axis": question["axis"], "prompt": question["prompt"].strip(), "options": shuffled,
            "correct_id": question["correct_id"],
            "explanation": f"{question['explanation'].strip()} В тексте: «{evidence}»",
            "generated_by": "llm"}, None


def validate_question(question: Any, page_analysis: dict[str, Any]) -> dict[str, Any] | None:
    return _check_question(question, page_analysis)[0]


def _candidates(response: str) -> list[dict[str, Any]]:
    try:
        payload = json.loads(response)
    except (ValueError, TypeError):
        return []
    questions = payload.get("questions", []) if isinstance(payload, dict) else []
    return [q for q in questions if isinstance(q, dict)][:6] if isinstance(questions, list) else []


async def ensure_questions(doc_id: int, page_no: int) -> list[dict[str, Any]]:
    with get_db() as conn:
        existing = _load_questions(conn, doc_id, page_no)
        page = conn.execute("SELECT raw_text FROM pages WHERE doc_id = ? AND page_no = ?", (doc_id, page_no)).fetchone()
    if page is None:
        raise ValueError("Страница не найдена")
    source_text = page["raw_text"] or ""
    existing_axes = {q["axis"] for q in existing}
    if existing_axes == {"concrete", "gist", "grammar"}:
        return existing
    analysis = await asyncio.to_thread(analyze.analyze_page, doc_id, page_no)
    new = []
    if "grammar" not in existing_axes:
        grammar = await asyncio.to_thread(grammar_question, analysis)
        if grammar:
            # Make the fast rules-based question available while the model is running.
            await asyncio.to_thread(_store_questions, doc_id, page_no, [grammar], source_text)
    if not {"concrete", "gist"}.issubset(existing_axes):
        system = prompt("quiz")
        user = f"Source text:\n{source_text}"
        try:
            async with asyncio.timeout(QUIZ_GENERATION_TIMEOUT):
                for attempt in range(2):
                    response = await get_provider().complete(system, user, max_tokens=1024,
                                                             temperature=0.2 if attempt == 0 else 0.0, json_schema=QUIZ_SCHEMA)
                    reasons = []
                    for candidate in _candidates(response):
                        question, reason = await asyncio.to_thread(_check_question, candidate, analysis)
                        if question is None:
                            reasons.append(f"{candidate.get('axis', '?')}: {reason}")
                        elif question["axis"] not in existing_axes and not any(q["axis"] == question["axis"] for q in new):
                            new.append(question)
                    if not response.strip() or {"concrete", "gist"} <= existing_axes | {q["axis"] for q in new}:
                        break
                    logger.info("Quiz attempt %d for %s/%s rejected: %s", attempt + 1, doc_id, page_no, "; ".join(reasons) or "no questions")
                    system += (" The previous attempt was rejected: " + ("; ".join(dict.fromkeys(reasons)) or "no valid questions") +
                               ". Fix exactly that. Remember: prompt, options and explanation in Russian; quotes copied verbatim.")
        except TimeoutError:
            pass  # The deterministic grammar question remains available.
    return await asyncio.to_thread(_store_questions, doc_id, page_no, new, source_text)
