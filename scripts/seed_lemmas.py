#!/usr/bin/env python3
"""Add lemmas the lexicon lacks, without translations or levels.

Source 1 — the Apertium Tatar monolingual lexicon (apertium-tat.tat.lexc, GPL-3.0), pinned to a
revision and stored as data/seeds/apertium-tat-lemmas.json.  Only content words are taken; the
continuation class gives the part of speech.
Source 2 — lemmas of the texts already stored in the database, analysed by the offline Apertium
analyser the lexicon seeds use.  New rows get level 6 so that a later corpus ranking or a
reviewer can lower them; `seed_translations.py fetch` glosses them afterwards.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import morph  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import get_db, init_db  # noqa: E402

REVISION = "18fe9e45d5672d6f6113291197449e7522df1b3e"
URL = f"https://raw.githubusercontent.com/apertium/apertium-tat/{REVISION}/apertium-tat.tat.lexc"
SEED = ROOT / "data/seeds/apertium-tat-lemmas.json"
SOURCE_FILE = ROOT / "data/seeds/apertium-tat-lemmas.source.json"
DICTIONARY_SOURCE = f"apertium-tat@{REVISION}"
DOCUMENTS_SOURCE = "documents"
CONTENT_POS = {"n", "v", "adj", "adv"}
# lexc continuation classes of the content words.  Names, numerals and clitics are skipped, and so are
# the `-RUS` classes: Russian loanwords with Russian phonology, which a Russian-speaking reader needs no gloss for.
CLASS_POS = {
    "N1": "n", "N3": "n", "N-COMPOUND-PX": "n",
    "A1": "adj", "A2": "adj", "A3": "adj", "A4": "adj",
    "V-TV-IR": "v", "V-TV-AR": "v", "V-IV-IR": "v", "V-IV-AR": "v",
    "ADV": "adv", "ADV-LANG": "adv", "ADV-WITH-KI": "adv",
}
ENTRY_RE = re.compile(r"^(\S+?)(?::(\S+))?\s+(\S+)\s*;")
LEMMA_RE = re.compile(r"[а-яёәөүҗңһ]+(?:-[а-яёәөүҗңһ]+)*")


def lexc_lemmas(text: str) -> list[dict]:
    pairs = set()
    for line in text.splitlines():
        body = line.split("!", 1)[0].strip()
        match = ENTRY_RE.match(body)
        if not match or body.startswith("LEXICON"):
            continue
        pos = CLASS_POS.get(match.group(3))
        if pos is None:
            continue
        # `%` escapes the following character: `%-` is a hyphen, `% ` a space inside a multiword entry.
        lemma = re.sub(r"%(.)", r"\1", match.group(1)).casefold()
        if len(lemma) >= 2 and LEMMA_RE.fullmatch(lemma):
            pairs.add((lemma, pos))
    return [{"lemma": lemma, "pos": pos} for lemma, pos in sorted(pairs)]


def fetch_seed(timeout: float = 60.0) -> int:
    with urllib.request.urlopen(urllib.request.Request(URL), timeout=timeout) as response:
        content = response.read()
    rows = lexc_lemmas(content.decode("utf-8"))
    if not rows:
        raise RuntimeError("No content lemmas parsed from the lexc source")
    SEED.parent.mkdir(parents=True, exist_ok=True)
    SEED.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    SOURCE_FILE.write_text(json.dumps({
        "url": URL, "revision": REVISION, "revision_date": "2021-07-20",
        "source_sha256": hashlib.sha256(content).hexdigest(), "license": "GPL-3.0", "entries": len(rows),
        "note": "Content lemmas (n, v, adj, adv) of the monolingual lexc; names, numerals and multiword entries excluded.",
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[lemmas] prepared seed: {len(rows)} lemma/POS pairs")
    return len(rows)


def document_lemmas() -> list[tuple[str, str]]:
    settings.morph_provider = "apertium"
    with get_db() as db:
        texts = [row[0] for row in db.execute("SELECT raw_text FROM pages WHERE raw_text IS NOT NULL")]
    pairs = set()
    for text in texts:
        for token in morph.analyze(text):
            if not token.unknown and token.lemma and token.pos in CONTENT_POS:
                pairs.add((token.lemma.casefold(), token.pos))
    return sorted(pairs)


def insert_missing(pairs: list[tuple[str, str]], level_source: str, source: str) -> int:
    now = int(time.time())
    with get_db() as db:
        before = db.execute("SELECT count(*) FROM lexicon").fetchone()[0]
        db.executemany(
            """INSERT OR IGNORE INTO lexicon(lemma,pos,level,level_source,source,updated_at)
               VALUES(?,?,6,?,?,?)""",
            [(lemma, pos, level_source, source, now) for lemma, pos in pairs])
        return db.execute("SELECT count(*) FROM lexicon").fetchone()[0] - before


def import_seed() -> dict:
    init_db()
    added = {"dictionary": 0, "documents": 0}
    if SEED.exists():
        rows = json.loads(SEED.read_text(encoding="utf-8"))
        added["dictionary"] = insert_missing([(row["lemma"], row["pos"]) for row in rows],
                                             "dictionary-default", DICTIONARY_SOURCE)
        print(f"[lemmas] dictionary seed: {len(rows)} pairs, added {added['dictionary']}")
    else:
        print("[lemmas] no dictionary seed file; run fetch first", file=sys.stderr)
    pairs = document_lemmas()
    added["documents"] = insert_missing(pairs, "text-default", DOCUMENTS_SOURCE)
    print(f"[lemmas] document texts: {len(pairs)} content lemmas, added {added['documents']}")
    return added


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("fetch", help="download the pinned lexc and rebuild the seed file")
    commands.add_parser("import", help="insert missing lemmas from the seed and from stored texts (offline)")
    args = parser.parse_args(argv)
    if args.command == "fetch":
        try:
            fetch_seed()
        except OSError as error:
            print(f"[lemmas] could not fetch the lexc source: {error}", file=sys.stderr)
            return 1
    else:
        import_seed()
    return 0


if __name__ == "__main__":
    sys.exit(main())
