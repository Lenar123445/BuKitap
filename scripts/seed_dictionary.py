#!/usr/bin/env python3
"""Import a reproducible, offline Tatar→Russian lemma seed from Apertium."""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.db import get_db, init_db

REVISION = "e5569234fce6effac8dbd0b68e08a1b52adf934f"
URL = f"https://raw.githubusercontent.com/apertium/apertium-tat-rus/{REVISION}/"
SEEDS = ROOT / "data/seeds"
PACK = SEEDS / "apertium-tat-rus.json"
SOURCE = f"apertium-tat-rus@{REVISION}"
TRANSLATION_SOURCE = "apertium-tat-rus"
# These describe an inflected/restricted reading, not a general lemma translation.
INFLECTED = {"gen", "dat", "acc", "loc", "abl", "ins", "prp", "advl", "attr", "comp", "ord",
             "imp", "pres", "past", "fut", "ger", "pass", "neg", "inf", "subst"}
POS = {"n", "np", "adj", "adv", "v", "vaux", "cop", "prn", "det", "num", "post", "postadv",
       "cnjcoo", "cnjsub", "cnjadv", "ij", "part", "mod_ass"}


def plain(node):
    result = node.text or ""
    for child in node:
        if child.tag == "b":
            result += " "
        elif child.tag != "s":
            raise ValueError("Unsupported dictionary markup")
        result += child.tail or ""
    return re.sub(r"\s+", " ", result).strip()


def dictionary_rows(xml: str) -> list[dict]:
    pairs = defaultdict(set)
    for entry in ET.fromstring(xml).findall("./section/e"):
        if entry.get("r") == "RL" or entry.get("i") == "yes":
            continue
        pair = entry.find("p")
        if pair is None:
            continue
        left, right = pair.find("l"), pair.find("r")
        if left is None or right is None:
            continue
        tags = [tag.get("n", "") for tag in left.findall("s")]
        if not tags or tags[0] not in POS:
            continue
        if any(tag in INFLECTED or tag.startswith(("px", "gpr_", "prc_")) for tag in tags[1:]):
            continue
        try:
            lemma, translation = plain(left), plain(right)
        except ValueError:
            continue
        if not re.fullmatch(r"[А-Яа-яЁёӘәӨөҮүҖҗҢңҺһ -]+", lemma) or not re.search(r"[А-Яа-яЁё]", translation):
            continue
        if tags[0] != "np":
            lemma = lemma.casefold()
        pairs[(lemma, tags[0])].add(translation)
    return [{"lemma": lemma, "pos": pos, "translation_ru": "; ".join(sorted(translations))}
            for (lemma, pos), translations in sorted(pairs.items())]


def fetch_pack():
    SEEDS.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(URL + "apertium-tat-rus.tat-rus.dix", timeout=45) as response:
        content = response.read()
    rows = dictionary_rows(content.decode())
    if not rows:
        raise RuntimeError("Empty source dictionary")
    for name in ("COPYING", "AUTHORS"):
        with urllib.request.urlopen(URL + name, timeout=30) as response:
            (SEEDS / f"apertium-tat-rus.{name}").write_bytes(response.read())
    PACK.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
    (SEEDS / "apertium-tat-rus.source.json").write_text(json.dumps({
        "url": URL + "apertium-tat-rus.tat-rus.dix", "revision": REVISION,
        "source_sha256": hashlib.sha256(content).hexdigest(), "license": "GPL-3.0",
        "entries": len(rows), "note": "Exact lemma/POS pairs; inflected-only entries excluded; no LLM translations."
    }, ensure_ascii=False, indent=2) + "\n")
    print(f"Prepared seed: {len(rows)} lemma/POS pairs")


def import_pack():
    rows = json.loads(PACK.read_text())
    init_db()
    now = int(time.time())
    with get_db() as db:
        before = db.execute("SELECT count(*), count(translation_ru) FROM lexicon").fetchone()
        db.executemany("""INSERT INTO lexicon(lemma,pos,translation_ru,source,translation_source,updated_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(lemma,pos) DO UPDATE SET
            translation_ru=excluded.translation_ru, source=excluded.source,
            translation_source=excluded.translation_source, updated_at=excluded.updated_at
            WHERE lexicon.translation_ru IS NULL OR trim(lexicon.translation_ru)=''""",
            [(row["lemma"], row["pos"], row["translation_ru"], SOURCE, TRANSLATION_SOURCE, now) for row in rows])
        after = db.execute("SELECT count(*), count(translation_ru) FROM lexicon").fetchone()
    print(f"Lexicon: {before[0]} → {after[0]}; with translation: {before[1]} → {after[1]}")
    print("Existing translations and levels preserved. New entries get level 6 until corpus ranking.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true", help="Rebuild the seed from pinned upstream sources")
    args = parser.parse_args()
    if args.fetch:
        fetch_pack()
    if not PACK.exists():
        parser.error("Seed file missing; run once with --fetch")
    import_pack()
