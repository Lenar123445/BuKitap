"""Conservative simplification: validate all seven gates or preserve the text."""

from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict
from functools import lru_cache
import hashlib
import json
import math
import re
import time
import threading
from typing import Any

from . import analyze, morph
from .config import settings
from .db import get_db, language_revision
from .llm.factory import ai_host, effective_model, effective_provider, get_provider
from .llm.prompts import prompt, prompt_revision
from .scoring import knobs

PAGE_GENERATION_TIMEOUT = 65
SELECTION_GENERATION_TIMEOUT = 60
_embedding_lock = threading.RLock()
_vector_cache = OrderedDict()


@lru_cache(maxsize=2)
def _local_encoder(model_name: str):
    """Never download a model on a reading request, even when enabled."""
    try:
        from sentence_transformers import SentenceTransformer
        import torch

        torch.set_num_threads(max(1, settings.embedding_threads))
        return SentenceTransformer(model_name, device="cpu", local_files_only=True)
    except Exception:
        return None


def embedding_vectors(texts: list[str]):
    if not getattr(settings, "embeddings_enabled", False):
        return None
    model = str(settings.embedding_model)
    # One CPU batch at a time; repeated source paragraphs/answers reuse normalized vectors.
    with _embedding_lock:
        encoder = _local_encoder(model)
        if encoder is None:
            return None
        try:
            missing = list(dict.fromkeys(text for text in texts if (model, text) not in _vector_cache))
            fresh = {}
            if missing:
                encoded = encoder.encode(missing, normalize_embeddings=True, show_progress_bar=False, batch_size=8)
                fresh = {text: tuple(float(v) for v in vector) for text, vector in zip(missing, encoded)}
            result = []
            for text in texts:
                key = (model, text)
                vector = fresh[text] if text in fresh else _vector_cache[key]
                _vector_cache[key] = vector
                _vector_cache.move_to_end(key)
                result.append(vector)
            while len(_vector_cache) > 256:
                _vector_cache.popitem(last=False)
            return result
        except Exception:
            return None


def semantic_available() -> bool:
    """Stage 5 rejects both a real meaning shift and a missing encoder; only the latter is hopeless."""
    return embedding_vectors(["Китап"]) is not None


def semantic_similarity(original: str, candidate: str) -> float | None:
    vectors = embedding_vectors([original, candidate])
    if vectors is None:
        return None
    return float(sum(float(a) * float(b) for a, b in zip(vectors[0], vectors[1])))


def _tokens(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    if "tokens" in analysis:
        return analysis["tokens"]
    return [token for p in analysis.get("paragraphs", []) for token in p.get("tokens", [])]


def _numbers(text: str, tokens: list[dict[str, Any]]) -> Counter:
    # A multiset also catches a repeated or deleted occurrence of a number.
    values = re.findall(r"\d+(?:[.,]\d+)?", text)
    values.extend(t["surface"].casefold() for t in tokens if
                  (t.get("pos") == "num" or "<num>" in t.get("tags", []))
                  and not any(c.isdigit() for c in t["surface"]))
    return Counter(values)


def _difficulty_excess(tokens: list[dict[str, Any]], threshold: float) -> float:
    """Total lexical difficulty above the reader's current threshold."""
    total = 0.0
    for token in tokens:
        level = token.get("level")
        if level is None:
            continue
        total += max(0.0, float(level) - float(threshold))
    return total


def validate(original: str, candidate: str, forbidden: set[str] | None = None,
             original_analysis: dict[str, Any] | None = None,
             lexical_threshold: float = 3.0) -> tuple[bool, int | None, str]:
    """Ordered validation. A missing semantic model is an explicit failure.

    Source and candidate are re-analysed with local Apertium so acceptance is
    deterministic even when Tugan Tel returns different ambiguous readings.
    ``original_analysis`` remains in the signature for compatibility with callers;
    it is intentionally not used for validation gates.
    """
    try:
        before = analyze.analyze_text_apertium(original)
        after = analyze.analyze_text_apertium(candidate)
    except morph.ApertiumUnavailableError:
        return False, 1, "Локальный Apertium недоступен; безопасную проверку упрощения выполнить нельзя."
    source_tokens, output_tokens = _tokens(before), _tokens(after)
    if (before.get("morphology", {}).get("mode") != "apertium"
            or after.get("morphology", {}).get("mode") != "apertium"):
        return False, 1, "Локальный Apertium недоступен; безопасную проверку упрощения выполнить нельзя."
    if not output_tokens or sum(bool(t.get("unknown")) for t in output_tokens) / len(output_tokens) > 0.15:
        return False, 1, "Модель предложила слишком много нераспознанных слов."
    output_lemmas = {t.get("lemma", "").casefold() for t in output_tokens if t.get("lemma")}
    if output_lemmas.intersection(lemma.casefold() for lemma in (forbidden or set())):
        return False, 2, "Сложные слова остались в предложенном варианте."
    if _numbers(original, source_tokens) != _numbers(candidate, output_tokens):
        return False, 3, "В предложенном варианте изменились числа."
    def names(tokens):
        return Counter(t["surface"] for t in tokens if t.get("pos") == "np" or "<np>" in t.get("tags", []))
    if names(source_tokens) != names(output_tokens):
        return False, 4, "В предложенном варианте изменились имена собственные."
    similarity = semantic_similarity(original, candidate)
    if similarity is None:
        return False, 5, "Проверка сохранения смысла недоступна; показан исходный текст с подсказками."
    if not math.isfinite(similarity) or similarity < 0.80:
        return False, 5, "Не удалось подтвердить сохранение смысла."
    if not original or not 0.5 <= len(candidate) / len(original) <= 1.5:
        return False, 6, "Объём предложенного варианта слишком сильно изменился."
    normalized_original = re.sub(r"\s+", " ", original.strip()).casefold()
    normalized_candidate = re.sub(r"\s+", " ", candidate.strip()).casefold()
    if normalized_candidate == normalized_original:
        return False, 7, "Модель не изменила текст: исходный фрагмент уже достаточно простой."

    source_difficulty = _difficulty_excess(source_tokens, lexical_threshold)
    output_difficulty = _difficulty_excess(output_tokens, lexical_threshold)
    if source_difficulty > 0:
        if output_difficulty >= source_difficulty:
            return False, 7, "Предложенный вариант не стал заметно проще."
    else:
        # When every known word is already within the reader's threshold, lexical excess
        # cannot prove an improvement. Stay conservative: accept only a measurable
        # lexical reduction or a shorter formulation that does not introduce harder words.
        source_levels = [float(t["level"]) for t in source_tokens if t.get("level") is not None]
        output_levels = [float(t["level"]) for t in output_tokens if t.get("level") is not None]
        if not source_levels or not output_levels:
            return False, 7, "Не удалось подтвердить, что предложенный вариант проще."
        source_mean = sum(source_levels) / len(source_levels)
        output_mean = sum(output_levels) / len(output_levels)
        source_max = max(source_levels)
        output_max = max(output_levels)
        lexical_improved = output_mean < source_mean and output_max <= source_max
        structurally_shorter = len(output_tokens) < len(source_tokens) and output_max <= source_max
        if not (lexical_improved or structurally_shorter):
            return False, 7, "Предложенный вариант не стал заметно проще."
    return True, None, "Смысл и факты сохранены, сложность снижена."


def _hints(analysis: dict[str, Any], controls: dict[str, Any]) -> tuple[list[dict], list[dict]]:
    tokens = _tokens(analysis)
    glosses = [
        {key: t.get(key) for key in ("surface", "start", "end", "lemma", "level", "translation_ru")}
        for t in tokens
        if t.get("translation_ru") and float(t.get("level") or 6) > controls["lexical_threshold"]
    ]
    # Even an elementary page can have useful glosses when the reader explicitly asks.
    if not glosses:
        glosses = [
            {key: t.get(key) for key in ("surface", "start", "end", "lemma", "level", "translation_ru")}
            for t in tokens if t.get("translation_ru") and float(t.get("level") or 6) > controls["level"]
        ]
    amount = math.ceil(len(tokens) * controls["morph_hint_fraction"])
    eligible = [t for t in tokens if t.get("tags") and not t.get("unknown")]
    eligible.sort(key=lambda t: (-len(t.get("tags", [])), t["start"]))
    selected = eligible[:amount]
    tags = sorted({tag for t in selected for tag in t.get("tags", [])})
    rules = {}
    if tags:
        with get_db() as conn:
            rows = conn.execute(f"SELECT * FROM morph_rules WHERE tag IN ({','.join('?' for _ in tags)})", tags)
            rules = {row["tag"]: dict(row) for row in rows}
    hints = []
    for token in sorted(selected, key=lambda t: t["start"]):
        hints.append({"surface": token["surface"], "start": token["start"], "end": token["end"],
                      "lemma": token.get("lemma"), "tags": token["tags"],
                      "rules": [rules[tag] for tag in token["tags"] if tag in rules]})
    return glosses, hints


def _prompt(text: str, analysis: dict[str, Any], controls: dict[str, Any], comment: str, context: str):
    from .lexicon import simplifications

    hard = {(t["lemma"], t["pos"]) for t in _tokens(analysis)
            if t.get("lemma") and t.get("pos") and float(t.get("level") or 6) > controls["lexical_threshold"]}
    replacements = simplifications(list(hard)) if hard else {}
    # Every lemma above the reader threshold must be visible to the model. Only
    # reviewed mappings are strict FORBIDDEN lemmas: those have a known safe
    # replacement and stage 2 can enforce that the hard form disappeared.
    hard_lemmas = {pair[0] for pair in hard}
    forbidden = {pair[0] for pair in replacements}
    pairs = ", ".join(f"{pair[0]} → {value['simple_lemma']}" for pair, value in replacements.items())
    system = prompt("simplify") + f" Split sentences longer than {controls['max_sentence_words']} words."
    user = (
        f"HARD LEMMAS: {', '.join(sorted(hard_lemmas)) or 'none'}\n"
        f"FORBIDDEN: {', '.join(sorted(forbidden)) or 'none'}\n"
        f"SUBSTITUTIONS: {pairs or 'none'}\n"
    )
    if comment.strip():
        user += f"READER DID NOT UNDERSTAND: {comment.strip()}\nChange only what this difficulty requires.\n"
    if context and context != text:
        # Only nearby context, without sending the same paragraph twice.
        position = context.find(text)
        nearby = (context[max(0, position - 180):position] + " […] " +
                  context[position + len(text):position + len(text) + 180]
                  if position >= 0 else context[:360])
        user += f"CONTEXT (excerpt; do not include it in the answer): {nearby}\n"
    user += f"SOURCE: {text}"
    return system, user, forbidden


async def adapt_text(text: str, state: dict[str, Any], comment: str = "", context: str = "") -> dict[str, Any]:
    controls = knobs(state, comment)
    analysis = await asyncio.to_thread(analyze.analyze_text, text)
    glosses, morph_hints = await asyncio.to_thread(_hints, analysis, controls)
    result = {"text": text, "original": text, "mode": "gloss", "request_mode": controls["mode"],
              "validated": False, "fail_stage": None, "glosses": glosses, "morph_hints": morph_hints,
              "knobs": controls, "message": "Исходный текст сохранён. Подсказки помогают понять сложные слова."}
    if not text.strip():
        return result
    system, user, forbidden = await asyncio.to_thread(_prompt, text, analysis, controls, comment, context)
    provider = get_provider()
    try:
        # A single selection must also return before the browser's 90-second timeout.
        async with asyncio.timeout(SELECTION_GENERATION_TIMEOUT):
            for attempt in range(2):
                candidate = await provider.complete(system, user, max_tokens=512, temperature=0.2 if attempt == 0 else 0.0)
                if not candidate.strip():
                    result["message"] = "Упрощение недоступно для этого запроса. Показан оригинал со словарными подсказками."
                    break
                valid, stage, message = await asyncio.to_thread(
                    validate, text, candidate, forbidden, analysis, controls["lexical_threshold"]
                )
                if valid:
                    # Assemble rewritten offsets before marking the result validated.
                    updated = await asyncio.to_thread(analyze.analyze_text, candidate)
                    rewritten_glosses, rewritten_hints = await asyncio.to_thread(_hints, updated, controls)
                    result.update(text=candidate, mode=controls["mode"], validated=True, fail_stage=None,
                                  message=message, glosses=rewritten_glosses, morph_hints=rewritten_hints)
                    break
                result.update(fail_stage=stage, message=message)
                if stage == 5 and not await asyncio.to_thread(semantic_available):
                    # A second generation cannot repair missing infrastructure, and with a paid
                    # provider it would spend a second request on an equally doomed candidate.
                    break
                system += f" The previous attempt was rejected: {message} Fix exactly that cause and keep every original fact."
    except TimeoutError:
        result["message"] = "Упрощение заняло слишком много времени. Показан оригинал с подсказками."
    return result


async def adapt_page(doc_id: int, page_no: int, user_id: int, state: dict[str, Any], comment: str = "", on_progress=None) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute("SELECT raw_text FROM pages WHERE doc_id = ? AND page_no = ?", (doc_id, page_no)).fetchone()
    if row is None:
        raise ValueError("Страница не найдена")
    text = row["raw_text"] or ""
    controls = knobs(state, comment)
    cache_key = hashlib.sha256(json.dumps({"version": 5, "prompts": prompt_revision(),
                                          "text": text, "context": text, "comment": comment,
                                          "language_revision": language_revision(),
                                          "knobs": controls, "provider": effective_provider(),
                                          "model": effective_model(),
                                          # The endpoint, never the token: rotating a key must not drop the cache.
                                          "ai_host": ai_host(),
                                          "embedding_model": settings.embedding_model,
                                          "embeddings": getattr(settings, "embeddings_enabled", False)},
                                         ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    with get_db() as conn:
        cached = conn.execute("SELECT result, validated, created_at FROM adaptations WHERE doc_id = ? AND page_no = ? "
                              "AND user_id = ? AND scope = 'page' AND knobs_hash = ? ORDER BY id DESC LIMIT 1",
                              (doc_id, page_no, user_id, cache_key)).fetchone()
    # Revisit failed online generations after a health interval, so recovery is visible.
    if cached and (cached["validated"] or effective_provider() == "mock" or time.time() - cached["created_at"] < 30):
        payload = json.loads(cached["result"])
        payload["cached"] = True
        return payload
    original_analysis = await asyncio.to_thread(analyze.analyze_text, text)
    original_glosses, original_hints = await asyncio.to_thread(_hints, original_analysis, controls)
    # Each paragraph is rewritten independently, keeping paragraph separators untouched.
    pieces, cursor, glosses, morph_hints, results = [], 0, [], [], []
    timed_out = False
    paragraphs = list(re.finditer(r"[^\n]+(?:\n(?!\n)[^\n]+)*", text))
    try:
        async with asyncio.timeout(PAGE_GENERATION_TIMEOUT):
            for index, match in enumerate(paragraphs, 1):
                if on_progress:
                    await on_progress({"type":"progress","paragraph":index,"total":len(paragraphs)})
                pieces.append(text[cursor:match.start()])
                offset = sum(map(len, pieces))
                result = await adapt_text(match.group(), state, comment, context=text)
                if on_progress and result["validated"]:
                    await on_progress({"type":"paragraph","paragraph":index,"total":len(paragraphs),"text":result["text"]})
                pieces.append(result["text"])
                for item in result["glosses"]:
                    glosses.append({**item, "start": item["start"] + offset, "end": item["end"] + offset})
                for item in result["morph_hints"]:
                    morph_hints.append({**item, "start": item["start"] + offset, "end": item["end"] + offset})
                results.append(result)
                cursor = match.end()
                if not result["validated"]:
                    # The whole page falls back, so further generations cannot change the result.
                    break
    except TimeoutError:
        timed_out = True
    pieces.append(text[cursor:])
    all_valid = not timed_out and bool(results) and all(r["validated"] for r in results)
    result = {"original": text, "text": "".join(pieces) if all_valid else text, "validated": all_valid,
              "mode": controls["mode"] if all_valid else "gloss", "request_mode": controls["mode"],
              "fail_stage": next((r["fail_stage"] for r in results if r["fail_stage"] is not None), None),
              "glosses": glosses if all_valid else original_glosses,
              "morph_hints": morph_hints if all_valid else original_hints, "knobs": controls,
              "message": ("Текст упрощён с сохранением смысла." if all_valid else
                          "Показан оригинал с подсказками: упрощение не прошло проверку."), "cached": False}
    if timed_out:
        result["message"] = "Упрощение заняло слишком много времени. Показан оригинал с подсказками."
    with get_db() as conn:
        conn.execute("INSERT INTO adaptations (doc_id,page_no,user_id,scope,knobs_hash,comment,result,validated,fail_stage,created_at) "
                     "VALUES (?,?,?,'page',?,?,?,?,?,?)", (doc_id, page_no, user_id, cache_key, comment,
                      json.dumps(result, ensure_ascii=False), int(all_valid), result["fail_stage"], int(time.time())))
    return result
