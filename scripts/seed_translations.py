#!/usr/bin/env python3
"""Machine translations (Yandex Translate, tt→ru) for lexicon rows no dictionary covers.

`fetch` sends untranslated content lemmas to Yandex over a direct connection and appends the
results to data/seeds/yandex-translations.json after every batch, so an interruption loses
nothing and a rerun never pays for the same lemma twice.  A lemma whose machine translation
failed the quality filter is stored with `null` for the same reason.  `import` is offline and
fills only rows whose translation is still empty: dictionary glosses stay authoritative.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import re
import sys
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import morph  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import get_db, init_db  # noqa: E402

SEED = ROOT / "data/seeds/yandex-translations.json"
SOURCE_FILE = ROOT / "data/seeds/yandex-translations.source.json"
URL = "https://translate.api.cloud.yandex.net/translate/v2/translate"
TRANSLATION_SOURCE = "yandex-mt"
# Proper names, abbreviations and function words are not worth a paid gloss.
SKIPPED_POS = ("np", "abbr", "post", "cnjcoo", "cnjsub", "prn", "det", "ij", "part")
BATCH_LEMMAS = 150
BATCH_CHARS = 9000
PAUSE = 0.2
MAX_TRANSLATION = 60
RETRIES = 6
LATIN_RE = re.compile(r"[A-Za-z]")
EDGE_PUNCTUATION = " \t\"'«»“”‘’„.,;:!?()[]-–—"


class YandexError(RuntimeError):
    """The service refused the request; retrying would not help."""


def clean_translation(lemma: str, raw: str) -> str | None:
    text = raw.strip(EDGE_PUNCTUATION).casefold()
    if not text or "\n" in text or len(text) > MAX_TRANSLATION:
        return None
    if text == lemma.casefold() or LATIN_RE.search(text):
        return None
    return text


def query_text(lemma: str, pos: str) -> str:
    """Verbs are cited as stems (кит); Yandex reads a stem as an order and the verbal noun (китү) as an infinitive."""
    if pos not in ("v", "vaux"):
        return lemma
    variants = (["<ger>", "<nom>"],) if pos == "vaux" else (["<iv>", "<ger>", "<nom>"], ["<tv>", "<ger>", "<nom>"])
    return next((form for tags in variants if (form := morph.generate(lemma, pos, tags))), lemma)


def batches(items: list[tuple], max_items: int = BATCH_LEMMAS, max_chars: int = BATCH_CHARS) -> list[list[tuple]]:
    """Split items whose first element is the text to send, by count and by characters."""
    result: list[list[tuple]] = []
    current: list[tuple] = []
    chars = 0
    for item in items:
        if current and (len(current) >= max_items or chars + len(item[0]) > max_chars):
            result.append(current)
            current, chars = [], 0
        current.append(item)
        chars += len(item[0])
    if current:
        result.append(current)
    return result


def load_seed() -> dict[tuple[str, str], str | None]:
    if not SEED.exists():
        return {}
    return {(row["lemma"], row["pos"]): row["translation_ru"] for row in json.loads(SEED.read_text(encoding="utf-8"))}


def save_seed(entries: dict[tuple[str, str], str | None], characters: int) -> None:
    SEED.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"lemma": lemma, "pos": pos, "translation_ru": translation}
            for (lemma, pos), translation in sorted(entries.items())]
    SEED.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    SOURCE_FILE.write_text(json.dumps({
        "service": "Yandex Translate API v2", "url": URL, "direction": "tt-ru",
        "date": dt.date.today().isoformat(), "count": sum(value is not None for value in entries.values()),
        "rejected": sum(value is None for value in entries.values()), "characters": characters,
        "note": "Machine translations of isolated lemmas (verbs as verbal nouns); only rows without a dictionary gloss use them.",
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def previous_source() -> dict:
    if not SOURCE_FILE.exists():
        return {}
    return json.loads(SOURCE_FILE.read_text(encoding="utf-8"))


def pending_pairs(limit: int | None, pos: list[str] | None) -> list[tuple[str, str]]:
    sql = f"""SELECT lemma, pos FROM lexicon
              WHERE (translation_ru IS NULL OR trim(translation_ru)='')
                AND pos NOT IN ({",".join("?" * len(SKIPPED_POS))})"""
    params: list = list(SKIPPED_POS)
    if pos:
        sql += f" AND pos IN ({','.join('?' * len(pos))})"
        params.extend(pos)
    sql += " ORDER BY level, freq_rank NULLS LAST, lemma, pos"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    with get_db() as db:
        return [(row["lemma"], row["pos"]) for row in db.execute(sql, params)]


def translate_batch(client: httpx.Client, texts: list[str]) -> list[str]:
    body = {"folderId": settings.yandex_folder_id, "texts": texts,
            "sourceLanguageCode": "tt", "targetLanguageCode": "ru"}
    headers = {"Authorization": f"Api-Key {settings.yandex_api_key}"}
    delay = 1.0
    for _ in range(RETRIES):
        response = client.post(URL, json=body, headers=headers)
        if response.status_code == 200:
            translations = [item["text"] for item in response.json()["translations"]]
            if len(translations) != len(texts):
                raise YandexError(f"Yandex returned {len(translations)} translations for {len(texts)} texts")
            return translations
        if response.status_code == 429 or response.status_code >= 500:
            print(f"[translations] HTTP {response.status_code}, retry in {delay:.0f}s", flush=True)
            time.sleep(delay)
            delay = min(delay * 2, 30)
            continue
        raise YandexError(f"Yandex returned HTTP {response.status_code}: {response.text[:300]}")
    raise YandexError(f"Yandex kept failing after {RETRIES} attempts")


def fetch(limit: int | None, pos: list[str] | None, client: httpx.Client | None = None) -> dict:
    if not settings.yandex_api_key or not settings.yandex_folder_id:
        raise YandexError("YANDEX_API_KEY and YANDEX_FOLDER_ID are required in .env")
    init_db()
    entries = load_seed()
    characters = int(previous_source().get("characters", 0))
    pairs = [pair for pair in pending_pairs(limit, pos) if pair not in entries]
    groups = batches([(query_text(lemma, pos_tag), lemma, pos_tag) for lemma, pos_tag in pairs])
    print(f"[translations] pending {len(pairs)} lemmas in {len(groups)} batches; "
          f"seed already holds {len(entries)}", flush=True)
    started = time.monotonic()
    accepted = sent = 0
    client = client or httpx.Client(trust_env=False, timeout=30)
    with client:
        for index, group in enumerate(groups, 1):
            texts = [text for text, _, _ in group]
            translations = translate_batch(client, texts)
            for (text, lemma, pos_tag), raw in zip(group, translations):
                translation = clean_translation(text, raw)
                entries[(lemma, pos_tag)] = translation
                accepted += translation is not None
            characters += sum(len(text) for text in texts)
            sent += len(group)
            save_seed(entries, characters)
            if index % 10 == 0 or index == len(groups):
                print(f"[translations] batch {index}/{len(groups)}: sent {sent}, accepted {accepted}, "
                      f"{time.monotonic() - started:.0f}s", flush=True)
            if index < len(groups):
                time.sleep(PAUSE)
    return {"sent": sent, "accepted": accepted, "rejected": sum(value is None for value in entries.values()),
            "characters": characters, "seconds": round(time.monotonic() - started, 1)}


def import_seed() -> dict:
    init_db()
    rows = [(translation, TRANSLATION_SOURCE, int(time.time()), lemma, pos)
            for (lemma, pos), translation in load_seed().items() if translation]
    with get_db() as db:
        before = db.execute(
            "SELECT count(*) FROM lexicon WHERE translation_ru IS NOT NULL AND trim(translation_ru)<>''").fetchone()[0]
        changed = db.executemany(
            """UPDATE lexicon SET translation_ru=?, translation_source=?, updated_at=?
               WHERE lemma=? AND pos=? AND (translation_ru IS NULL OR trim(translation_ru)='')""", rows).rowcount
        after = db.execute(
            "SELECT count(*) FROM lexicon WHERE translation_ru IS NOT NULL AND trim(translation_ru)<>''").fetchone()[0]
    print(f"[translations] seed rows {len(rows)}, filled {changed}; with translation {before} → {after}")
    return {"seed": len(rows), "filled": changed, "before": before, "after": after}


def stats() -> None:
    init_db()
    with get_db() as db:
        for column in ("pos", "level"):
            print(f"\n  {column:<6} total  with  without")
            for row in db.execute(
                f"""SELECT {column} AS key, count(*) AS total,
                           sum(translation_ru IS NOT NULL AND trim(translation_ru)<>'') AS translated
                    FROM lexicon GROUP BY {column} ORDER BY total DESC"""):
                print(f"  {str(row['key']):<6} {row['total']:>5} {row['translated']:>5} {row['total'] - row['translated']:>8}")
        total, translated = db.execute(
            "SELECT count(*), sum(translation_ru IS NOT NULL AND trim(translation_ru)<>'') FROM lexicon").fetchone()
    print(f"\n  lexicon {total}, with translation {translated}, without {total - translated}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    fetch_parser = commands.add_parser("fetch", help="translate untranslated lemmas with Yandex, then import")
    fetch_parser.add_argument("--limit", type=int, default=None, help="at most this many lemmas")
    fetch_parser.add_argument("--pos", nargs="+", default=None, help="restrict to these parts of speech")
    commands.add_parser("import", help="fill empty translations from the seed file (offline)")
    commands.add_parser("stats", help="translation coverage by part of speech and level")
    args = parser.parse_args(argv)
    if args.command == "fetch":
        try:
            summary = fetch(args.limit, args.pos)
        except YandexError as error:
            print(f"[translations] stopped: {error}", file=sys.stderr)
            return 1
        print(f"[translations] fetched: {summary}")
        import_seed()
    elif args.command == "import":
        import_seed()
    else:
        stats()
    return 0


if __name__ == "__main__":
    sys.exit(main())
