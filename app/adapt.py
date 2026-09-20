"""Conservative simplification: validate all seven gates or preserve the text."""

from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict
from functools import lru_cache
import hashlib
import json
import math
import re
import sqlite3
import time
import threading
from typing import Any
from weakref import WeakValueDictionary

from . import analyze, morph
from .config import settings
from .db import get_db, language_revision
from .llm.factory import ai_host, effective_model, effective_provider, get_provider
from .llm.base import LLMUnavailable
from .llm.prompts import prompt, prompt_revision
from .scoring import knobs

PAGE_GENERATION_TIMEOUT = 65
SELECTION_GENERATION_TIMEOUT = 60
_embedding_lock = threading.RLock()
_vector_cache = OrderedDict()
# Locks exist only while a caller owns or waits for one. Include the event loop so
# application lifespans and tests never reuse an asyncio primitive from another loop.
_page_locks = WeakValueDictionary()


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


def _numbers(text: str, tokens: list[dict[str, Any]]) -> tuple[Counter, set]:
    """Digits must survive exactly; a spelled-out numeral must survive, but not its repetitions.

    «бер» is also Tatar for the indefinite article, so an honest rephrasing («бардыр бер авыл» ->
    «бер авыл бар») changes how often it occurs without touching a single fact.
    """
    digits = Counter(re.findall(r"\d+(?:[.,]\d+)?", text))
    words = {t["surface"].casefold() for t in tokens
             if (t.get("pos") == "num" or "<num>" in t.get("tags", []))
             and not any(c.isdigit() for c in t["surface"])}
    return digits, words


def _difficulty_excess(tokens: list[dict[str, Any]], threshold: float) -> float:
    """Total lexical difficulty above the reader's current threshold."""
    total = 0.0
    for token in tokens:
        level = token.get("level")
        if level is None:
            level = 6  # Missing dictionary coverage is not evidence of an easy word.
        total += max(0.0, float(level) - float(threshold))
    return total


def _lemma_level(analysis: dict[str, Any], pair: tuple[str, str]) -> float:
    return max((float(t.get("level") or 6) for t in _tokens(analysis)
                if (t.get("lemma"), t.get("pos")) == pair), default=6.0)


def _dictionary_candidate(analysis: dict, threshold: float | None = None) -> str | None:
    """Inflect approved replacements locally.

    A broader word loses a nuance (сукмак 'path' -> юл 'road'), so above A2 only exact synonyms are
    used. Below B1 the trade is the other way round: a reader who does not know the rare specific
    word gains more from the common general one than from the nuance, gate 5 still guards the
    meaning of the whole sentence, and the original stays one click away.
    """
    from .lexicon import simplifications
    tokens = [t for t in _tokens(analysis) if t.get("lemma") and t.get("pos") != "np"
              and (threshold is None or float(t.get("level") or 6) > threshold)]
    try:
        # A selection (no threshold) is a word the reader asked about, so a broader word helps there too.
        broader_ok = threshold is None or threshold < 3
        mappings = simplifications([(t["lemma"], t["pos"]) for t in tokens], synonyms_only=not broader_ok)
    except sqlite3.OperationalError:
        return None  # Without a dictionary there is no sanctioned replacement to propose.
    source = analysis["text"]
    replacements = []
    for token in tokens:
        mapping = mappings.get((token["lemma"], token["pos"]))
        if not mapping:
            continue
        if morph.generate_form(token["lemma"], token["pos"], token["tags"], surface=token["surface"]) != token["surface"]:
            continue  # Compound/unsupported readings must round-trip before substitution.
        form = morph.generate_form(mapping["simple_lemma"], token["pos"], token["tags"], surface=token["surface"])
        if form and form != token["surface"]:
            replacements.append((token["start"], token["end"], form))
    if not replacements:
        return None
    for start, end, form in reversed(replacements):
        source = source[:start] + form + source[end:]
    return source


def _context_pair(original: str, candidate: str, context: str, start: int | None):
    if not context or context == original:
        return None
    # An offset from the stored page disambiguates repeated words in one paragraph.
    if start is None:
        if context.count(original) != 1:
            return None
        start = context.find(original)
    if start < 0 or context[start:start + len(original)] != original:
        return None
    left = context[max(0, start - 180):start]
    right = context[start + len(original):start + len(original) + 180]
    return left + original + right, left + candidate + right


def validate(original: str, candidate: str, forbidden: set[str] | None = None,
             original_analysis: dict[str, Any] | None = None,
             lexical_threshold: float = 3.0, *, context: str = "",
             context_start: int | None = None, targeted: set[str] | None = None) -> tuple[bool, int | None, str]:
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
    source_digits, source_words = _numbers(original, source_tokens)
    output_digits, output_words = _numbers(candidate, output_tokens)
    if source_digits != output_digits or source_words != output_words:
        return False, 3, "В предложенном варианте изменились числа."
    def names(tokens):
        return Counter(t["surface"] for t in tokens if t.get("pos") == "np" or "<np>" in t.get("tags", []))
    if names(source_tokens) != names(output_tokens):
        return False, 4, "В предложенном варианте изменились имена собственные."
    def negatives(tokens):
        return sum("<neg>" in t.get("tags", []) or t["surface"].casefold() in {"түгел", "юк"} for t in tokens)
    if negatives(source_tokens) != negatives(output_tokens):
        return False, 3, "В предложенном варианте изменилось отрицание."
    normalized_original = re.sub(r"\s+", " ", original.strip()).casefold()
    normalized_candidate = re.sub(r"\s+", " ", candidate.strip()).casefold()
    if normalized_candidate == normalized_original:
        return False, 7, "Модель вернула исходный фрагмент без упрощения."
    # Word embeddings are not calibrated like sentence embeddings. A known synonym
    # with the exact locally generated inflection provides lexical evidence; context
    # alone must never validate an arbitrary replacement of one word.
    mapped = _dictionary_candidate(before) if len(source_tokens) <= 2 else None
    proven_word = mapped is not None and mapped == candidate
    contextual = _context_pair(original, candidate, context, context_start) if proven_word else None
    similarity = semantic_similarity(*(contextual or (original, candidate)))
    if similarity is None:
        return False, 5, "Проверка сохранения смысла недоступна; показан исходный текст с подсказками."
    if not math.isfinite(similarity) or (similarity < 0.80 and not (proven_word and contextual is None)):
        return False, 5, "Не удалось подтвердить сохранение смысла."
    if not original or (not proven_word and not 0.5 <= len(candidate) / len(original) <= 1.5):
        return False, 6, "Объём предложенного варианта слишком сильно изменился."

    # A comment names one word. Rewriting a single sentence around it cannot lower the lexical
    # excess of a whole block, so the bar for a targeted request is the reader's own: the word he
    # named is gone. Meaning, facts and volume are still checked above.
    if targeted and not output_lemmas.intersection(lemma.casefold() for lemma in targeted):
        return True, None, "Непонятное слово заменено, смысл сохранён."

    source_difficulty = _difficulty_excess(source_tokens, lexical_threshold)
    output_difficulty = _difficulty_excess(output_tokens, lexical_threshold)
    if source_difficulty > 0:
        # Two ways to be simpler, because the reader asked for both: easier words, or the same words
        # in shorter, direct sentences. A page of poetry often has no synonym for a single hard word,
        # and unfolding an inverted line is then the whole of the simplification.
        source_max = max((float(t.get("level") or 6) for t in source_tokens), default=6.0)
        output_max = max((float(t.get("level") or 6) for t in output_tokens), default=6.0)
        if output_difficulty > source_difficulty or output_max > source_max:
            return False, 7, "Предложенный вариант не стал заметно проще."
    else:
        # When every known word is already within the reader's threshold, lexical excess
        # cannot prove an improvement. Stay conservative: accept only a measurable
        # lexical reduction or a shorter formulation that does not introduce harder words.
        source_levels = [float(t.get("level") or 6) for t in source_tokens]
        output_levels = [float(t.get("level") or 6) for t in output_tokens]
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
    translation that gave up («әз → н») or one that merely transliterated the word (Биниһая → бинихая)."""
    translation = str(token.get("translation_ru") or "").strip().casefold()
    if len(translation) < 2:
        return False
    lemma = str(token.get("lemma") or "").casefold()
    return translation not in {lemma, token["surface"].casefold(), lemma.translate(TATAR_TO_RUSSIAN)}


GLOSS_KEYS = ("surface", "start", "end", "lemma", "level", "translation_ru")
VERB_POS = {"v", "vaux", "vblex", "vbser", "vbmod"}
RUSSIAN_VERB_ENDINGS = ("ть", "ться", "чь", "чься")


def _machine_glossed(tokens: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """Which (lemma, pos) got their Russian from machine translation rather than a reviewed source."""
    pairs = {(str(t.get("lemma")), str(t.get("pos"))) for t in tokens if t.get("lemma") and t.get("pos")}
    if not pairs:
        return set()
    lemmas = sorted({lemma for lemma, _ in pairs})
    with get_db() as conn:
        try:
            rows = conn.execute(
                f"SELECT lemma, pos FROM lexicon WHERE translation_source = 'yandex-mt' "
                f"AND lemma IN ({','.join('?' for _ in lemmas)})", lemmas).fetchall()
        except sqlite3.OperationalError:
            return set()  # A dictionary without provenance cannot tell a machine gloss from a reviewed one.
    return {(row["lemma"], row["pos"]) for row in rows} & pairs


def _usable_glosses(tokens: list[dict[str, Any]], threshold: float) -> list[dict]:
    """Glosses the reader can trust, at most one per lemma.

    Two kinds of junk come out of the dictionary. A machine translation of a verb that holds no
    Russian verb at all («алкышлаш → аплодисменты») translated some other reading of the word, so
    it is dropped; a phrase that does contain one («авырай → становиться тяжелым») is kept.
    A second surface of a lemma already glossed in this block («китапханәгә» after «Китапханәдә»)
    repeats the same word to the reader, so only the first occurrence is kept.
    """
    candidates = [t for t in tokens if _informative(t) and float(t.get("level") or 6) > threshold]
    machine = _machine_glossed(candidates)
    glosses, seen = [], set()
    for token in candidates:
        lemma = str(token.get("lemma") or "").casefold()
        if lemma in seen:
            continue
        translation = str(token.get("translation_ru") or "").strip().casefold()
        if ((str(token.get("lemma")), str(token.get("pos"))) in machine
                and token.get("pos") in VERB_POS
                and not any(word.endswith(RUSSIAN_VERB_ENDINGS) for word in re.findall(r"[^\W\d_]+", translation))):
            continue
        seen.add(lemma)
        glosses.append({key: token.get(key) for key in GLOSS_KEYS})
    return glosses


def _hints(analysis: dict[str, Any], controls: dict[str, Any]) -> tuple[list[dict], list[dict]]:
    tokens = _tokens(analysis)
    glosses = _usable_glosses(tokens, controls["lexical_threshold"])
    # Even an elementary page can have useful glosses when the reader explicitly asks.
    if not glosses:
        glosses = _usable_glosses(tokens, controls["level"])
    amount = math.ceil(len(tokens) * controls["morph_hint_fraction"])
    eligible = [t for t in tokens if t.get("tags") and not t.get("unknown")]
    eligible.sort(key=lambda t: (-len(t.get("tags", [])), t["start"]))
    selected = eligible[:amount]
    tags = sorted({tag for t in selected for tag in t.get("tags", [])})
    rules = {}
    if tags:
        with get_db() as conn:
            try:
                rows = conn.execute(f"SELECT * FROM morph_rules WHERE tag IN ({','.join('?' for _ in tags)})", tags)
                rules = {row["tag"]: dict(row) for row in rows}
            except sqlite3.OperationalError:
                pass  # Without the rule table a hint still shows the tags themselves.
    hints = []
    for token in sorted(selected, key=lambda t: t["start"]):
        hints.append({"surface": token["surface"], "start": token["start"], "end": token["end"],
                      "lemma": token.get("lemma"), "tags": token["tags"],
                      "rules": [rules[tag] for tag in token["tags"] if tag in rules]})
    return glosses, hints


def _same_word(word: str, form: str) -> bool:
    """Tatar affixes are suffixes, so a quoted word and the form in the text share a stem."""
    if len(word) < 3 or len(form) < 3:
        return False
    if word == form:
        return True
    short, long = sorted((word, form), key=len)
    return len(short) >= 4 and long.startswith(short) and len(long) - len(short) <= 4


def _mentioned(comment: str, analysis: dict[str, Any], limit: int = 3) -> set[str]:
    """Lemmas of the words the reader named in his comment.

    The comment is written in Russian around a Tatar word quoted as the reader saw it («слово
    балкый»), while the text may hold only an inflected form of it and the dictionary only the
    lemma («балкы»), so a quoted word matches a token by surface, by lemma or by a shared stem.
    Proper names are never named this way: they must survive the rewrite letter for letter.
    """
    words = {w.casefold() for w in re.findall(r"[^\W\d_]{3,}", comment)}
    named = set()
    for token in _tokens(analysis):
        lemma = str(token.get("lemma") or "").casefold()
        surface = str(token.get("surface") or "").casefold()
        if not lemma or token.get("pos") == "np" or lemma in named:
            continue
        if any(_same_word(word, surface) or _same_word(word, lemma) for word in words):
            named.add(lemma)
            if len(named) >= limit:
                break
    return named


def _prompt(text: str, analysis: dict[str, Any], controls: dict[str, Any], comment: str, context: str,
            *, selection: bool = False, context_start: int | None = None):
    from .lexicon import simplifications

    hard = {(t["lemma"], t["pos"]) for t in _tokens(analysis)
            if t.get("lemma") and t.get("pos") and float(t.get("level") or 6) > controls["lexical_threshold"]}
    eligible = {(t["lemma"], t["pos"]) for t in _tokens(analysis) if t.get("lemma") and t.get("pos")} if selection else hard
    replacements = simplifications(list(eligible), synonyms_only=controls["lexical_threshold"] >= 3) if eligible else {}
    # Every lemma above the reader threshold must be visible to the model. Only
    # reviewed mappings are strict FORBIDDEN lemmas: those have a known safe
    # replacement and stage 2 can enforce that the hard form disappeared.
    by_level = sorted(hard, key=lambda pair: -_lemma_level(analysis, pair))
    # A word the reader named is hard by his own report, whatever the dictionary level says, and
    # forbidding it is the only way stage 2 can enforce that the rewrite actually touched it.
    named = _mentioned(comment, analysis) if comment.strip() else set()
    hard_lemmas = {pair[0] for pair in by_level[:24]} | {pair[0] for pair in replacements} | named
    forbidden = {pair[0] for pair in replacements} | named
    pairs = ", ".join(f"{pair[0]} → {value['simple_lemma']}" for pair, value in replacements.items())
    system = prompt("simplify") + f" Split sentences longer than {controls['max_sentence_words']} words."
    if selection:
        system += " Edit only SOURCE, the selected fragment. Return only its replacement; never return the surrounding context."
        if len(_tokens(analysis)) == 1:
            system += " SOURCE is a single word. Return only one simpler word in the same grammatical form."
    user = (
        f"HARD LEMMAS: {', '.join(sorted(hard_lemmas)) or 'none'}\n"
        f"FORBIDDEN: {', '.join(sorted(forbidden)) or 'none'}\n"
        f"SUBSTITUTIONS: {pairs or 'none'}\n"
    )
    if comment.strip():
        user += f"READER DID NOT UNDERSTAND: {comment.strip()}\nChange only what this difficulty requires.\n"
        if named:
            surfaces = [t["surface"] for t in _tokens(analysis) if str(t.get("lemma") or "").casefold() in named]
            user += (f"THE READER NAMED: {', '.join(dict.fromkeys(surfaces)) or ', '.join(sorted(named))}\n"
                     "Replace exactly this word with a simpler everyday Tatar word in the same "
                     "grammatical form, and leave every other word of SOURCE unchanged.\n")
    if selection and context and context != text:
        # Only a selected fragment needs its surroundings; a page block is rewritten on its own.
        position = context_start if context_start is not None else context.find(text)
        nearby = (context[max(0, position - 180):position + len(text) + 180]
                  if position >= 0 else context[:360])
        user += f"CONTEXT (read-only; never output it): {nearby}\n"
    user += f"SOURCE: {text}"
    return system, user, forbidden, named


def _fit_lines(candidate: str, source: str) -> str:
    """The page owns its line structure; a model likes to space verses out with blank lines.

    An inserted blank line shifts every following line against the glosses, which are placed by
    offset, so the reader sees the hints under the wrong words.
    """
    lines = [line.rstrip() for line in candidate.strip().splitlines()]
    if "\n" not in source:
        return " ".join(" ".join(lines).split())
    if not any(not line.strip() for line in source.splitlines()):
        lines = [line for line in lines if line.strip()]
    return "\n".join(lines)


def _selection_output(candidate: str, original: str, context: str, start: int | None) -> str:
    """Recover a replacement only if the model kept ALL surrounding text verbatim."""
    if not context or context == original:
        return candidate
    if start is None:
        if context.count(original) != 1:
            return candidate
        start = context.find(original)
    if start < 0 or context[start:start + len(original)] != original:
        return candidate
    prefix, suffix = context[:start], context[start + len(original):]
    if (prefix or suffix) and candidate.startswith(prefix) and candidate.endswith(suffix):
        end = len(candidate) - len(suffix) if suffix else len(candidate)
        if end > len(prefix):
            return candidate[len(prefix):end].strip()
    return candidate


def _answer_tokens(text: str) -> int:
    """Room for the whole rewrite: Tatar Cyrillic runs about one token per two characters."""
    return max(512, min(4096, len(text) // 2 + 400))


GATE_FEEDBACK = {
    1: "Use valid Tatar words and grammatical forms.",
    2: "Replace every FORBIDDEN lemma: use its suggested synonym, or the simplest everyday Tatar word with the same meaning.",
    3: "Preserve every number and every negation.",
    4: "Preserve every proper name exactly.",
    5: "Keep exactly the original meaning; do not add or remove facts.",
    6: "Return only a replacement for SOURCE, never the surrounding context.",
    7: "Use simpler words; a change of punctuation or equally difficult words is not simplification.",
}


def _comment_explanation(analysis: dict[str, Any], named: set[str], candidate: str, validated: bool) -> str:
    """One Russian sentence telling the reader what his comment actually changed."""
    tokens = _tokens(analysis)
    word = next((t["surface"] for t in tokens if str(t.get("lemma") or "").casefold() in named), None)
    if not validated:
        if word:
            return f"Простого синонима для «{word}» нет; оставили слово и дали перевод."
        return "Упростить фрагмент не удалось; показан оригинал с подсказками."
    if not word:
        return "Переписали фрагмент проще по вашему комментарию."
    before = {t["surface"].casefold() for t in tokens}
    fresh = next((w for w in re.findall(r"[^\W\d_]+", candidate) if w.casefold() not in before), None)
    if fresh:
        return f"Заменили «{word}» на «{fresh}» — так проще."
    return f"Переписали фрагмент так, чтобы «{word}» стало понятнее."


async def adapt_text(text: str, state: dict[str, Any], comment: str = "", context: str = "", *,
                     selection: bool = False, context_start: int | None = None,
                     trace: list[dict] | None = None) -> dict[str, Any]:
    controls = knobs(state, comment)
    # Prompt, hints, and validation must agree about lemmas. Local adaptation must
    # also not depend on a remote morphology service before its inference timeout.
    try:
        analysis = await asyncio.to_thread(analyze.analyze_text_apertium, text)
        full_morphology = True
    except morph.ApertiumUnavailableError:
        from dataclasses import asdict
        tokens = [asdict(t) for t in morph._fixture_analysis(text)]
        analysis = {"text": text, "tokens": tokens}
        full_morphology = False
    glosses, morph_hints = await asyncio.to_thread(_hints, analysis, controls)
    result = {"text": text, "original": text, "mode": "gloss", "request_mode": controls["mode"],
              "validated": False, "fail_stage": None, "glosses": glosses, "morph_hints": morph_hints,
              "knobs": controls, "reason_code": "unchanged", "engine": "none", "attempts": 0,
              "message": "Исходный текст сохранён. Подсказки помогают понять сложные слова."}
    named: set[str] = set()

    def finish(payload: dict[str, Any]) -> dict[str, Any]:
        if comment.strip():
            payload["comment_explanation"] = _comment_explanation(analysis, named, payload["text"],
                                                                  payload["validated"])
        return payload

    if not text.strip():
        return finish(result)
    if not full_morphology:
        result.update(fail_stage=1,reason_code="morphology_unavailable",
                      message="Локальный Apertium недоступен. Показан исходный фрагмент.")
        return finish(result)
    system, user, forbidden, named = await asyncio.to_thread(_prompt, text, analysis, controls, comment, context,
        selection=selection,context_start=context_start)
    provider = get_provider()
    dictionary_candidate = None

    async def assess(candidate, engine):
        valid, stage, message = await asyncio.to_thread(validate,text,candidate,forbidden,analysis,
            controls["lexical_threshold"],context=context,context_start=context_start,targeted=named)
        if trace is not None:
            trace.append({"engine":engine,"candidate":candidate,"validated":valid,"fail_stage":stage,"message":message})
        if valid:
            updated = await asyncio.to_thread(analyze.analyze_text_apertium, candidate)
            rewritten_glosses, rewritten_hints = await asyncio.to_thread(_hints, updated, controls)
            result.update(text=candidate,mode=controls["mode"],validated=True,fail_stage=None,
                          reason_code="simplified",engine=engine,message=message,
                          glosses=rewritten_glosses,morph_hints=rewritten_hints)
            if engine == "dictionary":
                result["message"] = "Подобран более простой словарный синоним с сохранением формы слова."
        else:
            result.update(fail_stage=stage,reason_code="unchanged" if candidate == text else f"validation_{stage}",message=message)
        return valid, stage

    try:
        async with asyncio.timeout(SELECTION_GENERATION_TIMEOUT):
            # A reviewed one-word equivalence needs inflection, not free generation.
            # This remains available while the LLM prepares background questions.
            dictionary_candidate = await asyncio.to_thread(_dictionary_candidate,analysis,
                None if selection else controls["lexical_threshold"])
            if selection and len(_tokens(analysis)) == 1 and dictionary_candidate:
                if (await assess(dictionary_candidate,"dictionary"))[0]:
                    return finish(result)
            # The dictionary costs nothing and cannot invent a word. When the model is unreachable
            # the reader still gets the sanctioned replacements instead of an untouched page.
            if dictionary_candidate and provider.offline and (await assess(dictionary_candidate,"dictionary"))[0]:
                return finish(result)
            for attempt in range(2):
                result["attempts"] += 1
                candidate = await provider.complete(system,user,max_tokens=_answer_tokens(text),temperature=0.0,
                                                    raise_on_error=True,wait_for_slot=45 if selection else None)
                if trace is not None:
                    trace.append({"engine":effective_provider(),"raw_output":candidate})
                candidate = (_selection_output(candidate.strip(),text,context,context_start) if selection
                             else _fit_lines(candidate,text))
                if not candidate.strip():
                    result["message"] = ("Модель не подключена — показан оригинал с подсказками." if provider.offline
                                         else "Модель не предложила упрощение — показан оригинал с подсказками.")
                    break
                valid, stage = await assess(candidate,effective_provider())
                if valid:
                    break
                if stage == 5 and not await asyncio.to_thread(semantic_available):
                    result["reason_code"] = "embeddings_unavailable"
                    break
                if dictionary_candidate and (await assess(dictionary_candidate,"dictionary"))[0]:
                    break
                if candidate == text and not forbidden:
                    break
                system += " Previous attempt rejected. " + GATE_FEEDBACK.get(stage, "Return only the simplified SOURCE.")
    except LLMUnavailable as exc:
        # The service refused or vanished mid-request; the dictionary is still a valid simplification.
        if dictionary_candidate and (await assess(dictionary_candidate,"dictionary"))[0]:
            return finish(result)
        result.update(reason_code=exc.code,message=exc.message)
    except TimeoutError:
        result.update(reason_code="timeout",message="Модель не успела закончить упрощение за 60 секунд. Показан исходный фрагмент.")
    return finish(result)


BLOCK_CHARS = 420


def _blocks(text: str) -> list["_Span"]:
    """Units the model can actually rewrite in one answer.

    Prefer line and sentence boundaries, then spaces for long prose sentences.
    Offsets stay those of the page, including separators omitted from model input.
    """
    units: list[_Span] = []
    for paragraph in re.finditer(r"[^\n]+(?:\n(?!\n)[^\n]+)*", text):
        body, base = paragraph.group(), paragraph.start()
        if len(body) <= BLOCK_CHARS:
            units.append(_Span(base, body))
            continue
        start = 0
        while start < len(body):
            while start < len(body) and body[start].isspace():
                start += 1
            if start == len(body):
                break
            end = min(start + BLOCK_CHARS, len(body))
            if end < len(body):
                window = body[start:end + 1]
                newline = window.rfind("\n")
                sentences = list(re.finditer(r'[.!?…][»”")\]]*\s+', window))
                spaces = list(re.finditer(r"\s+", window))
                if newline > 0:
                    end = start + newline
                elif sentences:
                    end = start + sentences[-1].start() + len(sentences[-1].group().rstrip())
                elif spaces:
                    end = start + spaces[-1].start()
            value = body[start:end].rstrip()
            units.append(_Span(base + start, value))
            start = end
    return units


class _Span:
    """The slice of a page the splitter produced, with the page offsets adapt_page relies on."""

    def __init__(self, start: int, value: str):
        self._start, self._value = start, value

    def start(self) -> int:
        return self._start

    def end(self) -> int:
        return self._start + len(self._value)

    def group(self) -> str:
        return self._value


async def adapt_page(doc_id: int, page_no: int, user_id: int, state: dict[str, Any], comment: str = "", on_progress=None) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute("SELECT raw_text FROM pages WHERE doc_id = ? AND page_no = ?", (doc_id, page_no)).fetchone()
    if row is None:
        raise ValueError("Страница не найдена")
    text = row["raw_text"] or ""
    controls = knobs(state, comment)
    cache_key = hashlib.sha256(json.dumps({"version": 7, "prompts": prompt_revision(),
                                          "text": text, "context": text, "comment": comment,
                                          "language_revision": language_revision(),
                                          "knobs": controls, "provider": effective_provider(),
                                          "model": effective_model(),
                                          # The endpoint, never the token: rotating a key must not drop the cache.
                                          "ai_host": ai_host(),
                                          "embedding_model": settings.embedding_model,
                                          "embeddings": getattr(settings, "embeddings_enabled", False)},
                                         ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    lock_key = (asyncio.get_running_loop(), str(settings.db_path), doc_id, page_no, cache_key)
    lock = _page_locks.setdefault(lock_key, asyncio.Lock())
    async with lock:
        # A prefetch and a click can miss the cache together. Recheck after the
        # first generation instead of issuing another expensive model request.
        return await _adapt_page_result(doc_id, page_no, user_id, state, comment,
                                        text, controls, cache_key, on_progress)


async def _adapt_page_result(doc_id, page_no, user_id, state, comment,
                             text, controls, cache_key, on_progress):
    with get_db() as conn:
        # One validated simplification per text, level and model serves every reader; user_id stays on the row.
        cached = conn.execute("SELECT id, result, validated, created_at FROM adaptations WHERE doc_id = ? AND page_no = ? "
                              "AND scope = 'page' AND knobs_hash = ? AND validated = 1 ORDER BY id DESC LIMIT 1",
                              (doc_id, page_no, cache_key)).fetchone()
        if cached is None:
            # A personal row may be an unvalidated fallback: recovery for this reader only.
            cached = conn.execute("SELECT id, result, validated, created_at FROM adaptations WHERE doc_id = ? AND page_no = ? "
                                  "AND user_id = ? AND scope = 'page' AND knobs_hash = ? ORDER BY id DESC LIMIT 1",
                                  (doc_id, page_no, user_id, cache_key)).fetchone()
    # Revisit failed online generations after a health interval, so recovery is visible.
    if cached and (cached["validated"] or effective_provider() == "mock" or time.time() - cached["created_at"] < 30):
        payload = json.loads(cached["result"])
        payload["cached"] = True
        payload["adaptation_id"] = cached["id"]
        return payload
    original_analysis = await asyncio.to_thread(analyze.analyze_text, text)
    original_glosses, original_hints = await asyncio.to_thread(_hints, original_analysis, controls)
    # Each paragraph is rewritten independently, keeping paragraph separators untouched.
    pieces, cursor, glosses, morph_hints, results = [], 0, [], [], []
    timed_out = False
    paragraphs = _blocks(text)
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
                          next((r.get("message") for r in results if not r["validated"] and r.get("message")),
                               "Показан оригинал с подсказками: упрощение не прошло проверку.")), "cached": False}
    if timed_out:
        result["message"] = "Упрощение заняло слишком много времени. Показан оригинал с подсказками."
    with get_db() as conn:
        saved = conn.execute("INSERT INTO adaptations (doc_id,page_no,user_id,scope,knobs_hash,comment,result,validated,fail_stage,created_at) "
                     "SELECT ?,?,?,'page',?,?,?,?,?,? WHERE EXISTS ("
                     "SELECT 1 FROM pages WHERE doc_id=? AND page_no=? AND COALESCE(raw_text,'')=?)",
                     (doc_id, page_no, user_id, cache_key, comment,
                      json.dumps(result, ensure_ascii=False), int(all_valid), result["fail_stage"], int(time.time()),
                      doc_id, page_no, text))
        if saved.rowcount == 0:
            raise ValueError("Страница изменилась или была удалена.")
        result["adaptation_id"] = saved.lastrowid
    return result
