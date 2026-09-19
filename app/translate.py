"""Dictionary and Yandex translations. Language models are never used here."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from pathlib import Path

from app import lexicon, morph
from app.config import settings
from app.db import get_db

FIXTURES_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "translations.json"
YANDEX_URL = "https://translate.api.cloud.yandex.net/translate/v2/translate"


def _fixture(text: str, direction: str) -> str | None:
    try:
        entries = json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(entries, dict):
        return None
    if isinstance(entries.get(direction), dict):
        value = entries[direction].get(text)
    elif direction == "tt-ru":
        value = entries.get(text)
    else:
        value = next((key for key, item in entries.items() if item == text), None)
    return value if isinstance(value, str) else None


async def translate_text(text: str, direction: str = "tt-ru") -> str | None:
    if direction not in {"tt-ru", "ru-tt"}:
        raise ValueError("Поддерживаются только направления tt-ru и ru-tt.")
    text = text.strip()
    if not text:
        return None
    key = hashlib.sha256(f"{direction}\0{text}".encode()).hexdigest()
    with get_db() as db:
        cached = db.execute("SELECT dst_text FROM translation_cache WHERE src_hash=?", (key,)).fetchone()
    if cached:
        return cached["dst_text"]
    translated = _fixture(text, direction)
    if translated is None:
        api_key = getattr(settings, "yandex_api_key", "")
        folder_id = getattr(settings, "yandex_folder_id", "")
        if not api_key or not folder_id or len(text) > 10000:
            return None
        try:
            import httpx

            source, target = direction.split("-")
            async with httpx.AsyncClient(timeout=8.0) as client:
                response = await client.post(
                    YANDEX_URL,
                    headers={"Authorization": f"Api-Key {api_key}"},
                    json={"folderId": folder_id, "texts": [text], "sourceLanguageCode": source, "targetLanguageCode": target},
                )
                response.raise_for_status()
                translated = response.json()["translations"][0]["text"]
                if not isinstance(translated, str) or not translated.strip():
                    return None
        except (ImportError, OSError, ValueError, KeyError, IndexError, TypeError):
            return None
        except httpx.HTTPError:
            return None
    with get_db() as db:
        db.execute(
            """INSERT INTO translation_cache(src_hash,direction,src_text,dst_text,ts)
               VALUES(?,?,?,?,?) ON CONFLICT(src_hash) DO UPDATE SET dst_text=excluded.dst_text,ts=excluded.ts""",
            (key, direction, text, translated, int(time.time())),
        )
    return translated


async def selection_translation(text: str, sentence: str) -> dict:
    tokens = await asyncio.to_thread(morph.analyze, text)
    entries = lexicon.lookup_many((token.lemma, token.pos) for token in tokens if not token.unknown)
    single = len(tokens) == 1
    token = tokens[0] if single else None
    entry = entries.get((token.lemma, token.pos), {}) if token else {}
    dictionary_translation = entry.get("translation_ru")
    # Always translate the containing sentence too, even for a dictionary hit.
    sentence_ru, selection_ru = await asyncio.gather(
        translate_text(sentence),
        translate_text(text) if not dictionary_translation else asyncio.sleep(0, result=None),
    )
    if single and token and not token.unknown and not dictionary_translation:
        # Store only a translation of the lemma, never that of an inflected word.
        lemma_ru = await translate_text(token.lemma)
        if lemma_ru:
            with get_db() as db:
                db.execute(
                    """INSERT INTO lexicon(lemma,pos,level,translation_ru,source,updated_at)
                       VALUES(?,?,6,?,'yandex',?) ON CONFLICT(lemma,pos) DO UPDATE SET
                       translation_ru=excluded.translation_ru,updated_at=excluded.updated_at
                       WHERE lexicon.translation_ru IS NULL OR lexicon.translation_ru=''""",
                    (token.lemma, token.pos, lemma_ru, int(time.time())),
                )
            dictionary_translation = lemma_ru
            entry = lexicon.lookup(token.lemma, token.pos) or {}
    words = [{
        "surface": item.surface, "lemma": item.lemma, "pos": item.pos,
        "translation": entries.get((item.lemma, item.pos), {}).get("translation_ru"),
        "level": entries.get((item.lemma, item.pos), {}).get("level"), "unknown": item.unknown,
    } for item in tokens]
    word = None
    if single and token:
        word = {
            "surface": token.surface, "lemma": token.lemma, "pos": token.pos,
            "translation": dictionary_translation or selection_ru, "level": entry.get("level"),
            "unknown": token.unknown, "tags": token.tags,
        }
        words = [word]
    translated = dictionary_translation or selection_ru
    note = "Перевод словарной формы. Перевод предложения помогает учесть контекст." if dictionary_translation else ""
    if not translated:
        note = "Перевод этого фрагмента пока недоступен. Для новых текстов нужен подключённый сервис перевода."
    elif not sentence_ru:
        note = (note + " Перевод полного предложения пока недоступен.").strip()
    return {
        "word": word, "words": words, "translation": translated,
        "sentence_ru": sentence_ru, "note": note,
        "source": "dictionary" if dictionary_translation else "translation_service" if translated else "unavailable",
    }
