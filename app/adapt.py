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


VALENCY_TAGS = {"<tv>", "<iv>"}


def _form_mismatch(source_tokens: list[dict[str, Any]], output_tokens: list[dict[str, Any]],
                   forbidden: set[str], candidate: str = "") -> str | None:
    """A substitution must carry the grammar of the word it replaces: сайрый → җырлый, not a bare җырла.

    The generated form settles it when the generator knows the word; otherwise the analyzer's tags do,
    minus valency, because the analyzer may pick another reading of the same lemma (юл<adj> for «Юл»).
    """
    from .lexicon import simplifications

    wanted = {f.casefold() for f in forbidden}
    hard = [(t["lemma"], t["pos"]) for t in source_tokens if t.get("lemma") and t["lemma"].casefold() in wanted]
    if not hard:
        return None
    replacements = simplifications(hard)
    surfaces = {t["surface"].casefold() for t in output_tokens}
    by_lemma: dict[str, list[dict[str, Any]]] = {}
    for token in output_tokens:
        if token.get("lemma"):
            by_lemma.setdefault(token["lemma"].casefold(), []).append(token)
    for token in source_tokens:
        value = replacements.get((token.get("lemma"), token.get("pos")))
        if not value:
            continue
        simple = value["simple_lemma"]
        expected = _inflected(simple, token.get("pos"), token.get("tags", []))
        if expected and expected.casefold() in surfaces:
            continue
        if " " in simple and simple.casefold() in candidate.casefold():
            continue
        form = set(token.get("tags", [])) - VALENCY_TAGS
        grammar = " ".join(token.get("tags", [])) or "словарная форма"
        used = by_lemma.get(simple.casefold(), [])
        if not used:
            # The hard word is gone but its sanctioned replacement is not there: the model improvised
            # («җырлы» for «сайрый»), and only supplied substitutions are allowed.
            return f"Вместо «{token['surface']}» нужна предложенная замена «{expected or simple}» в той же форме ({grammar})."
        if not any(set(t.get("tags", [])) - VALENCY_TAGS == form for t in used):
            return f"Замена «{simple}» должна стоять в той же форме, что «{token['surface']}» ({grammar})."
    return None


def validate(original: str, candidate: str, forbidden: set[str] | None = None,
             original_analysis: dict[str, Any] | None = None,
             lexical_threshold: float = 3.0) -> tuple[bool, int | None, str]:
    """Ordered validation. A missing semantic model is an explicit failure."""
    before = original_analysis or analyze.analyze_text(original)
    after = analyze.analyze_text(candidate)
    source_tokens, output_tokens = _tokens(before), _tokens(after)
    if after.get("morphology", {}).get("mode", "apertium") not in {"apertium", "tugantel"}:
        return False, 1, "Полный морфологический анализатор недоступен; показан оригинал с подсказками."
    if not output_tokens or sum(bool(t.get("unknown")) for t in output_tokens) / len(output_tokens) > 0.15:
        return False, 1, "Модель предложила слишком много нераспознанных слов."
    output_lemmas = {t.get("lemma", "").casefold() for t in output_tokens if t.get("lemma")}
    if output_lemmas.intersection(lemma.casefold() for lemma in (forbidden or set())):
        return False, 2, "Сложные слова остались в предложенном варианте."
    mismatch = _form_mismatch(source_tokens, output_tokens, forbidden or set(), candidate)
    if mismatch:
        return False, 2, mismatch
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


TATAR_TO_RUSSIAN = str.maketrans("әөүҗңһ", "аоужнх")


def _informative(token: dict[str, Any]) -> bool:
    """A gloss that repeats the word explains nothing: a name parsed as a noun (Булат → булат), a machine
    translation that gave up («әз → н») or merely transliterated the word (Биниһая → бинихая)."""
    translation = str(token.get("translation_ru") or "").strip().casefold()
    lemma = str(token.get("lemma") or "").casefold()
    if len(translation) < 2:
        return False
    return translation not in {lemma, token["surface"].casefold(), lemma.translate(TATAR_TO_RUSSIAN)}


def _hints(analysis: dict[str, Any], controls: dict[str, Any]) -> tuple[list[dict], list[dict]]:
    tokens = _tokens(analysis)
    glosses = [
        {key: t.get(key) for key in ("surface", "start", "end", "lemma", "level", "translation_ru")}
        for t in tokens
        if _informative(t) and float(t.get("level") or 6) > controls["lexical_threshold"]
    ]
    # Even an elementary page can have useful glosses when the reader explicitly asks.
    if not glosses:
        glosses = [
            {key: t.get(key) for key in ("surface", "start", "end", "lemma", "level", "translation_ru")}
            for t in tokens if _informative(t) and float(t.get("level") or 6) > controls["level"]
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


def _inflected(simple_lemma: str, pos: str | None, tags: list[str]) -> str | None:
    """Inflect the replacement like the word it stands for; a verb may differ in valency (сайра<iv>, җырла<tv>)."""
    if not pos or " " in simple_lemma:
        return None
    core = [tag for tag in tags if tag not in VALENCY_TAGS]
    valency = [tag for tag in tags if tag in VALENCY_TAGS]
    swapped = ["<tv>" if tag == "<iv>" else "<iv>" for tag in valency]
    for attempt in dict.fromkeys((tuple(tags), tuple(swapped + core), tuple(core))):
        form = morph.generate(simple_lemma, pos, list(attempt))
        if form:
            return form
    return None


def _rule_candidate(text: str, tokens: list[dict[str, Any]], replacements: dict) -> str | None:
    """The dictionary swap itself, inflected by the generator, before any model is asked.

    None as soon as one swap cannot be built with certainty; the model then gets its turn.
    """
    pieces, cursor, swapped = [], 0, False
    for token in sorted(tokens, key=lambda t: t["start"]):
        value = replacements.get((token.get("lemma"), token.get("pos")))
        if not value or token["start"] < cursor:
            continue
        form = _inflected(value["simple_lemma"], token.get("pos"), token.get("tags", []))
        if not form:
            return None
        if token["surface"][:1].isupper():
            form = form[:1].upper() + form[1:]
        pieces.extend((text[cursor:token["start"]], form))
        cursor, swapped = token["end"], True
    if not swapped:
        return None
    pieces.append(text[cursor:])
    return "".join(pieces)


def _mentioned(tokens: list[dict[str, Any]], comment: str) -> set[tuple[str, str]]:
    """The words a reader names in a comment count as hard whatever their level («не понял сайрый»)."""
    words = {w.casefold() for w in re.findall(r"\w+", comment)}
    if not words:
        return set()
    return {(t["lemma"], t["pos"]) for t in tokens if t.get("lemma") and t.get("pos")
            and (t["surface"].casefold() in words or t["lemma"].casefold() in words)}


def _prompt(text: str, analysis: dict[str, Any], controls: dict[str, Any], comment: str, context: str):
    from .lexicon import simplifications

    tokens = _tokens(analysis)
    hard = {(t["lemma"], t["pos"]) for t in tokens
            if t.get("lemma") and t.get("pos") and float(t.get("level") or 6) > controls["lexical_threshold"]}
    named = _mentioned(tokens, comment)
    hard |= named
    replacements = simplifications(list(hard)) if hard else {}
    forbidden = {pair[0] for pair in replacements}
    # The model gets the exact word to write, inflected by the generator: from "сайра → җырла" a weak
    # model produced a bare stem («җырла») and then a different word («җырлы»).
    first_token: dict[tuple, dict[str, Any]] = {}
    for token in tokens:
        if token.get("lemma"):
            first_token.setdefault((token["lemma"], token.get("pos")), token)
    lines = []
    for pair, value in replacements.items():
        token = first_token.get(pair)
        form = _inflected(value["simple_lemma"], pair[1], token.get("tags", [])) if token else None
        if form:
            lines.append(f"{token['surface']} → {form}")
        else:
            lines.append(f"{pair[0]} → {value['simple_lemma']} (in the text as «{token['surface'] if token else pair[0]}»: "
                         f"give the replacement the same grammatical form)")
    pairs = "; ".join(lines)
    system = prompt("simplify") + f" Split sentences longer than {controls['max_sentence_words']} words."
    user = f"FORBIDDEN: {', '.join(sorted(forbidden)) or 'none'}\nSUBSTITUTIONS: {pairs or 'none'}\n"
    if comment.strip():
        user += f"READER DID NOT UNDERSTAND: {comment.strip()}\nChange only what this difficulty requires.\n"
        surfaces = sorted({t["surface"] for t in tokens if (t.get("lemma"), t.get("pos")) in named})
        if surfaces:
            user += f"WORDS THE READER NAMED: {', '.join(surfaces)} — each of them must be replaced by a simpler word.\n"
    if context and context != text:
        # Only nearby context, without sending the same paragraph twice.
        position = context.find(text)
        nearby = (context[max(0, position - 180):position] + " […] " +
                  context[position + len(text):position + len(text) + 180]
                  if position >= 0 else context[:360])
        user += f"CONTEXT (excerpt; do not include it in the answer): {nearby}\n"
    user += f"SOURCE: {text}"
    return system, user, forbidden, replacements


async def _accept(result: dict[str, Any], candidate: str, controls: dict[str, Any], message: str) -> dict[str, Any]:
    # Assemble rewritten offsets before marking the result validated.
    updated = await asyncio.to_thread(analyze.analyze_text, candidate)
    rewritten_glosses, rewritten_hints = await asyncio.to_thread(_hints, updated, controls)
    result.update(text=candidate, mode=controls["mode"], validated=True, fail_stage=None,
                  message=message, glosses=rewritten_glosses, morph_hints=rewritten_hints)
    return updated


async def adapt_text(text: str, state: dict[str, Any], comment: str = "", context: str = "",
                     skip_easy: bool = False) -> dict[str, Any]:
    controls = knobs(state, comment)
    analysis = await asyncio.to_thread(analyze.analyze_text, text)
    glosses, morph_hints = await asyncio.to_thread(_hints, analysis, controls)
    result = {"text": text, "original": text, "mode": "gloss", "request_mode": controls["mode"],
              "validated": False, "fail_stage": None, "glosses": glosses, "morph_hints": morph_hints,
              "knobs": controls, "message": "Исходный текст сохранён. Подсказки помогают понять сложные слова."}
    if not text.strip():
        return result
    if skip_easy and not comment.strip() and _difficulty_excess(_tokens(analysis), controls["lexical_threshold"]) == 0:
        # Nothing above the reader's threshold: on a page this paragraph is already adapted, and
        # asking a model to change it would only trip check 7 and drop the whole page to the original.
        result.update(validated=True, mode=controls["mode"], unchanged=True,
                      message="Абзац уже соответствует уровню читателя — оставлен без изменений.")
        return result
    parts = await asyncio.to_thread(_prompt, text, analysis, controls, comment, context)
    system, user, forbidden = parts[:3]
    replacements = parts[3] if len(parts) > 3 else {}
    # Dictionary first: the sanctioned swaps, inflected by the generator, cost nothing and cannot
    # invent words. The model is asked when hard words remain; the dictionary version is then the floor.
    named = _mentioned(_tokens(analysis), comment)
    floor = None
    if replacements and (not comment.strip() or (named and named <= set(replacements))):
        swapped = await asyncio.to_thread(_rule_candidate, text, _tokens(analysis), replacements)
        if swapped:
            valid, _, _ = await asyncio.to_thread(validate, text, swapped, forbidden, analysis, controls["lexical_threshold"])
            if valid:
                updated = await _accept(result, swapped, controls, "Слова заменены по словарю; смысл и факты сохранены.")
                if _difficulty_excess(_tokens(updated), controls["lexical_threshold"]) == 0:
                    return result
                floor = dict(result)
    provider = get_provider()
    if floor is not None and getattr(provider, "offline", False):
        return result
    try:
        # A single selection must also return before the browser's 90-second timeout.
        async with asyncio.timeout(SELECTION_GENERATION_TIMEOUT):
            for attempt in range(2):
                candidate = await provider.complete(system, user, max_tokens=512, temperature=0.2 if attempt == 0 else 0.0)
                if not candidate.strip():
                    if floor is None:
                        result["message"] = ("Модель не подключена — показан оригинал с подсказками." if provider.offline
                                             else "Модель не предложила упрощение — показан оригинал с подсказками.")
                    break
                valid, stage, message = await asyncio.to_thread(
                    validate, text, candidate, forbidden, analysis, controls["lexical_threshold"]
                )
                if valid:
                    await _accept(result, candidate, controls, message)
                    break
                if floor is None:
                    result.update(fail_stage=stage, message=message)
                if stage == 5 and not await asyncio.to_thread(semantic_available):
                    # A second generation cannot repair missing infrastructure, and with a paid
                    # provider it would spend a second request on an equally doomed candidate.
                    break
                system += f" The previous attempt was rejected: {message} Fix exactly that cause and keep every original fact."
    except TimeoutError:
        if floor is None:
            result["message"] = "Упрощение заняло слишком много времени. Показан оригинал с подсказками."
    return result


async def adapt_page(doc_id: int, page_no: int, user_id: int, state: dict[str, Any], comment: str = "", on_progress=None) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute("SELECT raw_text FROM pages WHERE doc_id = ? AND page_no = ?", (doc_id, page_no)).fetchone()
    if row is None:
        raise ValueError("Страница не найдена")
    text = row["raw_text"] or ""
    controls = knobs(state, comment)
    cache_key = hashlib.sha256(json.dumps({"version": 8, "prompts": prompt_revision(),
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
                result = await adapt_text(match.group(), state, comment, context=text, skip_easy=True)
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
    every_valid = not timed_out and bool(results) and all(r["validated"] for r in results)
    changed = [r for r in results if r["validated"] and not r.get("unchanged")]
    all_valid = every_valid and bool(changed)
    if timed_out:
        message = "Упрощение заняло слишком много времени. Показан оригинал с подсказками."
    elif all_valid:
        message = ("Сложные слова заменены по словарю; смысл и факты сохранены."
                   if all("по словарю" in r.get("message", "") for r in changed) else "Текст упрощён с сохранением смысла.")
    elif every_valid:
        message = "Страница уже соответствует вашему уровню — текст оставлен без изменений."
    else:
        message = next((r.get("message") for r in results if not r["validated"] and r.get("message")),
                       "Показан оригинал с подсказками: упрощение не прошло проверку.")
    result = {"original": text, "text": "".join(pieces) if all_valid else text, "validated": all_valid,
              "mode": controls["mode"] if all_valid else "gloss", "request_mode": controls["mode"],
              "fail_stage": next((r["fail_stage"] for r in results if r["fail_stage"] is not None), None),
              "glosses": glosses if all_valid else original_glosses,
              "morph_hints": morph_hints if all_valid else original_hints, "knobs": controls,
              "message": message, "cached": False}
    with get_db() as conn:
        conn.execute("INSERT INTO adaptations (doc_id,page_no,user_id,scope,knobs_hash,comment,result,validated,fail_stage,created_at) "
                     "VALUES (?,?,?,'page',?,?,?,?,?,?)", (doc_id, page_no, user_id, cache_key, comment,
                      json.dumps(result, ensure_ascii=False), int(all_valid), result["fail_stage"], int(time.time())))
    return result
