#!/usr/bin/env python3
"""
seed_lexicon.py — наполнение лексикона для «Адаптив уку».

Собирает десятки тысяч татарских лемм из дампа tt.wikipedia, считает
частоты через морфоанализатор apertium-tat, назначает уровни, добирает
переводы через Яндекс.Переводчик и строит пары упрощения.

Этапы (каждый можно запускать отдельно, все резюмируемы):

    python scripts/seed_lexicon.py download
    python scripts/seed_lexicon.py extract
    python scripts/seed_lexicon.py count
    python scripts/seed_lexicon.py levels
    python scripts/seed_lexicon.py translate --limit 15000
    python scripts/seed_lexicon.py pairs
    python scripts/seed_lexicon.py stats

    python scripts/seed_lexicon.py all --limit 15000

Требования:
    apt install apertium apertium-tat
    pip install requests tqdm

Переменные окружения (или .env):
    APERTIUM_BIN      путь к tat.automorf.bin
    YANDEX_API_KEY    ключ сервисного аккаунта
    YANDEX_FOLDER_ID  идентификатор каталога
    DB_PATH           путь к SQLite (по умолчанию data/app.db)
"""

from __future__ import annotations

import argparse
import bz2
import hashlib
import html
import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

try:
    import requests
except ImportError:
    requests = None

# --------------------------------------------------------------------------
# Конфигурация
# --------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "data" / "corpus"
WORK.mkdir(parents=True, exist_ok=True)

DUMP_DATE = "20260901"
DUMP_URL = f"https://dumps.wikimedia.org/ttwiki/{DUMP_DATE}/ttwiki-{DUMP_DATE}-pages-articles.xml.bz2"
DUMP_SHA1 = "520366bceae20c6c759cf5f6962b0c90d735bf33"
DUMP_FILE = WORK / "ttwiki-latest-pages-articles.xml.bz2"
PLAIN_FILE = WORK / "corpus.txt"
FREQ_FILE = WORK / "freq.json"

DB_PATH = Path(os.environ.get("DB_PATH", ROOT / "data" / "app.db"))
if not DB_PATH.is_absolute():
    DB_PATH = ROOT / DB_PATH

LOCAL_RUNTIME = ROOT / ".runtime" / "apertium"
if (LOCAL_RUNTIME / "usr/bin/lt-proc").exists():
    os.environ["PATH"] = str(LOCAL_RUNTIME / "usr/bin") + os.pathsep + os.environ.get("PATH", "")
    os.environ["LD_LIBRARY_PATH"] = str(LOCAL_RUNTIME / "usr/lib/x86_64-linux-gnu") + os.pathsep + os.environ.get("LD_LIBRARY_PATH", "")

APERTIUM_CANDIDATES = [
    os.environ.get("APERTIUM_BIN", ""),
    str(LOCAL_RUNTIME / "usr/share/apertium/apertium-tat/tat.automorf.bin"),
    "/usr/share/apertium/apertium-tat/tat.automorf.bin",
    "/usr/local/share/apertium/apertium-tat/tat.automorf.bin",
]

YANDEX_URL = "https://translate.api.cloud.yandex.net/translate/v2/translate"
YANDEX_BATCH = 50          # текстов за запрос
YANDEX_PAUSE = 0.12        # пауза между запросами, с

# Границы частотных корзин -> уровень 1..6 (A1..C2)
LEVEL_BUCKETS = [
    (500,    1),
    (1500,   2),
    (4000,   3),
    (9000,   4),
    (20000,  5),
]
LEVEL_TAIL = 6

# Теги, которые считаем аффиксальными при расчёте morph_weight
AFFIX_TAG_RE = re.compile(
    r"<(pl|px\w+|gen|dat|acc|loc|abl|past|pres|fut|inf|ger|neg|"
    r"gpr_\w+|prc_\w+|p[123]|imp|cond|opt)>"
)

# Служебные части речи — их не упрощаем и не тащим в вопросы
FUNCTION_POS = {"post", "cnjcoo", "cnjsub", "prn", "det", "ij", "part"}

MIN_FREQ = 3               # леммы реже этого в лексикон не идут
MIN_LEMMA_LEN = 2


# --------------------------------------------------------------------------
# Утилиты
# --------------------------------------------------------------------------

def log(msg: str) -> None:
    print(f"[seed] {msg}", flush=True)


def die(msg: str) -> None:
    print(f"[seed] ОШИБКА: {msg}", file=sys.stderr)
    sys.exit(1)


def find_apertium() -> str:
    for cand in APERTIUM_CANDIDATES:
        if cand and Path(cand).exists():
            return cand
    die(
        "не найден tat.automorf.bin.\n"
        "        Установите: sudo apt install apertium apertium-tat\n"
        "        Либо укажите путь: APERTIUM_BIN=/path/to/tat.automorf.bin"
    )


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    schema = ROOT / "data" / "schema.sql"
    if schema.exists():
        conn.executescript(schema.read_text(encoding="utf-8"))
    return conn


# --------------------------------------------------------------------------
# Этап 1: загрузка дампа
# --------------------------------------------------------------------------

def step_download() -> None:
    if DUMP_FILE.exists():
        with DUMP_FILE.open("rb") as existing:
            if hashlib.file_digest(existing, "sha1").hexdigest() == DUMP_SHA1:
                log(f"проверенный дамп {DUMP_DATE} уже есть: {DUMP_FILE}")
                return

    log(f"качаю {DUMP_URL}")
    tmp = DUMP_FILE.with_suffix(".part")

    def hook(blocks, bs, total):
        if total > 0:
            pct = min(100, blocks * bs * 100 // total)
            print(f"\r[seed]   {pct}%", end="", flush=True)

    urllib.request.urlretrieve(DUMP_URL, tmp, reporthook=hook)
    print()
    with tmp.open("rb") as downloaded:
        if hashlib.file_digest(downloaded, "sha1").hexdigest() != DUMP_SHA1:
            die("контрольная сумма дампа не совпала; БД не изменена")
    shutil.move(tmp, DUMP_FILE)
    (WORK / "source.json").write_text(json.dumps({"source": DUMP_URL, "sha1": DUMP_SHA1,
                                                 "snapshot": DUMP_DATE}, indent=2))
    log(f"готово: {DUMP_FILE.stat().st_size/1e6:.1f} МБ")


# --------------------------------------------------------------------------
# Этап 2: XML -> плоский текст
# --------------------------------------------------------------------------

WIKI_CLEAN = [
    (re.compile(r"<ref[^>]*>.*?</ref>", re.S), " "),
    (re.compile(r"<[^>]+>"), " "),
    (re.compile(r"\{\{[^{}]*\}\}"), " "),
    (re.compile(r"\{\|.*?\|\}", re.S), " "),
    (re.compile(r"\[\[(?:[^\[\]|]*\|)?([^\[\]|]*)\]\]"), r"\1"),
    (re.compile(r"\[https?://\S+\s+([^\]]*)\]"), r"\1"),
    (re.compile(r"https?://\S+"), " "),
    (re.compile(r"^[*#:;=].*$", re.M), " "),
    (re.compile(r"'{2,}"), ""),
    (re.compile(r"&[a-z]+;"), " "),
]

# Кириллица + татарские дополнительные буквы
TATAR_WORD = re.compile(r"[А-Яа-яЁёӘәӨөҮүҖҗҢңҺһ]+(?:[-’'][А-Яа-яЁёӘәӨөҮүҖҗҢңҺһ]+)*")


def clean_wiki(raw: str) -> str:
    raw = html.unescape(raw)
    for _ in range(12):
        cleaned = re.sub(r"\{\{[^{}]*\}\}", " ", raw)
        if cleaned == raw:
            break
        raw = cleaned
    raw = re.sub(r"\[\[[^\[\]]*:[^\[\]]*\]\]", " ", raw)
    for pat, repl in WIKI_CLEAN:
        raw = pat.sub(repl, raw)
    return raw


def step_extract(max_articles: int = 0) -> None:
    if not DUMP_FILE.exists():
        die("дампа нет — сначала `download`")

    signature = {"version": 2, "dump_bytes": DUMP_FILE.stat().st_size,
                 "dump_mtime": DUMP_FILE.stat().st_mtime_ns, "max_articles": max_articles}
    metadata = WORK / "extract.json"
    if PLAIN_FILE.exists() and metadata.exists() and json.loads(metadata.read_text()).get("input") == signature:
        log("корпус уже собран из этого дампа с теми же параметрами")
        return
    log("распаковываю XML: только статьи, без редиректов")
    n_art = 0
    temporary = PLAIN_FILE.with_suffix(".part")
    with bz2.open(DUMP_FILE, "rb") as src, temporary.open("w", encoding="utf-8") as dst:
        events = ET.iterparse(src, events=("start", "end"))
        _, root = next(events)
        namespace = root.tag.split("}")[0] + "}"
        for event, page in events:
            if event != "end" or page.tag != namespace + "page":
                continue
            if page.findtext(namespace + "ns") == "0" and page.find(namespace + "redirect") is None:
                raw = page.findtext(f"{namespace}revision/{namespace}text") or ""
                words = TATAR_WORD.findall(clean_wiki(raw))
                if len(words) > 20:
                    dst.write(" ".join(words) + "\n")
                    n_art += 1
                    if n_art % 10000 == 0:
                        log(f"  {n_art} статей")
            page.clear()
            root.clear()
            if max_articles and n_art >= max_articles:
                break
    temporary.replace(PLAIN_FILE)
    metadata.write_text(json.dumps({"input": signature, "articles": n_art}))
    log(f"готово: {n_art} статей, {PLAIN_FILE.stat().st_size/1e6:.1f} МБ")


# --------------------------------------------------------------------------
# Этап 3: частоты лемм через lt-proc
# --------------------------------------------------------------------------

# ^словоформа/лемма<tags>/лемма2<tags>$   либо   ^*словоформа$
LU_RE = re.compile(r"\^([^/^$]+)((?:/[^/^$]+)*)\$")


def parse_lt_stream(out: str):
    """Разбирает поток apertium. Отдаёт (surface, lemma|None, pos|None, tags)."""
    for m in LU_RE.finditer(out):
        surface = m.group(1)
        tail = m.group(2)
        if surface.startswith("*") or not tail:
            yield surface.lstrip("*"), None, None, []
            continue
        # берём первый (наиболее короткий) разбор
        readings = [r for r in tail.split("/") if r]
        readings.sort(key=lambda r: r.count("<"))
        best = readings[0]
        if best.startswith("*"):
            yield surface, None, None, []
            continue
        tags = re.findall(r"<([^<>]+)>", best)
        lemma = best.split("<")[0]
        pos = tags[0] if tags else None
        yield surface, lemma, pos, tags


def run_lt_proc(bin_path: str, chunk: str) -> str:
    proc = subprocess.run(
        ["lt-proc", "-w", bin_path],
        input=chunk, capture_output=True, text=True, encoding="utf-8",
        timeout=120,
    )
    if proc.returncode != 0:
        die(f"lt-proc упал: {proc.stderr[:400]}")
    return proc.stdout


def count_surface_batch(batch: list[str], surfaces: Counter, stream: str):
    """Align each input form with its own line; split components cannot borrow its frequency."""
    lines = stream.splitlines()
    if len(lines) != len(batch):
        raise ValueError("Apertium changed batch boundaries; refusing inaccurate frequencies")
    freq, affix = Counter(), Counter()
    unknown = 0
    for surface, line in zip(batch, lines):
        reading = next((item for item in parse_lt_stream(line) if item[0] == surface), None)
        count = surfaces[surface]
        if reading is None or reading[1] is None or reading[2] is None:
            unknown += count
            continue
        _, lemma, pos, tags = reading
        lemma = lemma if pos == "np" else lemma.casefold()
        if len(lemma) < MIN_LEMMA_LEN or not re.fullmatch(TATAR_WORD.pattern + r"(?: " + TATAR_WORD.pattern + r")*", lemma):
            continue
        key = (lemma, pos)
        freq[key] += count
        affix[key] += count * len(AFFIX_TAG_RE.findall("".join(f"<{tag}>" for tag in tags)))
    return freq, affix, unknown


def step_count(chunk_chars: int = 2_000_000) -> None:
    """Analyze each unique surface once, weighting its reading by corpus frequency."""
    if not PLAIN_FILE.exists():
        die("корпуса нет — сначала `extract`")
    bin_path = find_apertium()
    signature = {"version": 4, "corpus_bytes": PLAIN_FILE.stat().st_size,
                 "corpus_mtime": PLAIN_FILE.stat().st_mtime_ns,
                 "analyzer_bytes": Path(bin_path).stat().st_size,
                 "analyzer_mtime": Path(bin_path).stat().st_mtime_ns}
    if FREQ_FILE.exists() and json.loads(FREQ_FILE.read_text()).get("input") == signature:
        log("частоты этого корпуса уже посчитаны")
        return
    log("считаю словоформы перед пакетным морфоанализом")
    surfaces = Counter()
    with PLAIN_FILE.open(encoding="utf-8") as source:
        for line in source:
            surfaces.update(TATAR_WORD.findall(line))
    total = sum(surfaces.values())
    log(f"словоупотреблений {total}; уникальных словоформ {len(surfaces)}")
    freq, affix_sum = Counter(), Counter()
    unknown = 0
    batch = []

    def flush():
        nonlocal unknown
        # A sentence boundary prevents accidental multiword entries across unrelated forms.
        stream = run_lt_proc(bin_path, ".\n".join(batch) + ".\n")
        counts, affixes, missing = count_surface_batch(batch, surfaces, stream)
        freq.update(counts)
        affix_sum.update(affixes)
        unknown += missing

    for index, surface in enumerate(surfaces, 1):
        batch.append(surface)
        if len(batch) >= 4000:
            flush()
            batch = []
            if index % 40000 == 0:
                log(f"  словоформ {index}/{len(surfaces)}, лемм {len(freq)}")
    if batch:
        flush()
    if sum(freq.values()) + unknown > total:
        raise ValueError("Corpus frequency accounting failed")
    payload = {"input": signature,
               "freq": {f"{lemma}\t{pos}": count for (lemma, pos), count in freq.items()},
               "affix": {f"{lemma}\t{pos}": affix_sum[(lemma, pos)] for lemma, pos in freq},
               "total": total, "unique_surfaces": len(surfaces), "unknown_rate": unknown / max(total, 1)}
    temporary = FREQ_FILE.with_suffix(".part")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(FREQ_FILE)
    log(f"лемм {len(freq)}, неразобранных словоупотреблений {unknown/max(total,1):.1%}; {FREQ_FILE}")

# --------------------------------------------------------------------------
# Этап 4: уровни -> lexicon
# --------------------------------------------------------------------------

def level_from_rank(rank: int) -> int:
    for bound, lvl in LEVEL_BUCKETS:
        if rank <= bound:
            return lvl
    return LEVEL_TAIL


def read_frequencies(path: Path) -> dict:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as source:
            return json.load(source)
    return json.loads(path.read_text(encoding="utf-8"))


def step_export() -> None:
    data = read_frequencies(FREQ_FILE)
    selected = {key: value for key, value in data["freq"].items() if value >= MIN_FREQ}
    payload = {"source": DUMP_URL, "dump_sha1": DUMP_SHA1, "minimum_frequency": MIN_FREQ,
               "method": "unique surface forms; minimum-tag Apertium reading; frequency weighted",
               "total": data["total"], "unknown_rate": data["unknown_rate"],
               "freq": selected, "affix": {key: data["affix"][key] for key in selected}}
    directory = ROOT / "data/seeds"
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f"wiki-{DUMP_DATE}-frequencies.json.gz"
    destination.write_bytes(gzip.compress(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(), mtime=0))
    log(f"офлайн-сид: {destination}, {len(selected)} пар lemma/POS")


def step_levels(frequency_file: Path | None = None) -> None:
    frequency_file = frequency_file or FREQ_FILE
    if not frequency_file.exists():
        die("частот нет — сначала `count`")

    data = read_frequencies(frequency_file)
    freq = data["freq"]
    affix = data["affix"]

    items = []
    for key, count in freq.items():
        if count < MIN_FREQ:
            continue
        lemma, pos = key.split("\t")
        items.append((lemma, pos, count, affix.get(key, 0)))

    items.sort(key=lambda x: (-x[2], x[0], x[1]))
    log(f"лемм после отсечки freq>={MIN_FREQ}: {len(items)}")

    now = int(time.time())
    rows = []
    for rank, (lemma, pos, count, aff) in enumerate(items, start=1):
        morph_weight = aff / count if count else 0.0
        lvl = level_from_rank(rank)
        # агглютинативная поправка: словоформы стабильно многоаффиксные
        if morph_weight > 2.5 and lvl < 6:
            lvl += 1
        rows.append((lemma, pos, lvl, rank, count, round(morph_weight, 3),
                     "wiki", now))

    conn = connect()
    with conn:                                  # одна транзакция на всё
        conn.executemany(
            """INSERT INTO lexicon
                 (lemma,pos,level,freq_rank,freq_abs,morph_weight,source,updated_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(lemma,pos) DO UPDATE SET
                 level=CASE WHEN lexicon.source='manual' THEN lexicon.level ELSE excluded.level END,
                 freq_rank=excluded.freq_rank,
                 freq_abs=excluded.freq_abs,
                 morph_weight=excluded.morph_weight,
                 updated_at=excluded.updated_at
               WHERE lexicon.freq_rank IS NOT excluded.freq_rank
                  OR lexicon.freq_abs IS NOT excluded.freq_abs
                  OR lexicon.morph_weight IS NOT excluded.morph_weight
                  OR (lexicon.source IS NOT 'manual' AND lexicon.level IS NOT excluded.level)""",
            rows,
        )
    conn.close()
    log(f"в lexicon записано {len(rows)} лемм")


# --------------------------------------------------------------------------
# Этап 5: переводы через Яндекс
# --------------------------------------------------------------------------

def yandex_translate(texts: list[str], api_key: str, folder_id: str,
                     src: str = "tt", dst: str = "ru") -> list[str]:
    if requests is None:
        die("нужен пакет requests: pip install requests")

    body = {
        "folderId": folder_id,
        "texts": texts,
        "sourceLanguageCode": src,
        "targetLanguageCode": dst,
    }
    headers = {
        "Authorization": f"Api-Key {api_key}",
        "Content-Type": "application/json",
    }

    delay = 1.0
    for attempt in range(6):
        r = requests.post(YANDEX_URL, json=body, headers=headers, timeout=30)
        if r.status_code == 200:
            return [t["text"] for t in r.json()["translations"]]
        if r.status_code in (429, 500, 502, 503, 504):
            log(f"  {r.status_code}, пауза {delay:.0f}с")
            time.sleep(delay)
            delay = min(delay * 2, 30)
            continue
        die(f"Яндекс вернул {r.status_code}: {r.text[:300]}")
    die("Яндекс не ответил после 6 попыток")


def step_translate(limit: int) -> None:
    api_key = os.environ.get("YANDEX_API_KEY", "")
    folder_id = os.environ.get("YANDEX_FOLDER_ID", "")
    if not api_key or not folder_id:
        die("нужны YANDEX_API_KEY и YANDEX_FOLDER_ID")

    conn = connect()
    cur = conn.execute(
        """SELECT lemma, pos FROM lexicon
           WHERE translation_ru IS NULL AND pos NOT IN ({})
           ORDER BY freq_rank LIMIT ?""".format(
            ",".join("?" * len(FUNCTION_POS))),
        (*FUNCTION_POS, limit),
    )
    pending = cur.fetchall()
    log(f"к переводу: {len(pending)} лемм")

    now = int(time.time())
    done = 0
    for i in range(0, len(pending), YANDEX_BATCH):
        batch = pending[i:i + YANDEX_BATCH]
        texts = [lemma for lemma, _ in batch]
        try:
            translated = yandex_translate(texts, api_key, folder_id)
        except SystemExit:
            raise
        except Exception as e:                  # сеть моргнула — не теряем прогресс
            log(f"  батч {i} пропущен: {e}")
            continue

        rows = [(tr.strip().lower(), now, lemma, pos)
                for (lemma, pos), tr in zip(batch, translated)]
        with conn:
            conn.executemany(
                "UPDATE lexicon SET translation_ru=?, updated_at=? "
                "WHERE lemma=? AND pos=?", rows)
        done += len(rows)
        if done % 1000 < YANDEX_BATCH:
            log(f"  переведено {done}/{len(pending)}")
        time.sleep(YANDEX_PAUSE)

    conn.close()
    log(f"переводов добавлено: {done}")


# --------------------------------------------------------------------------
# Этап 6: пары упрощения
# --------------------------------------------------------------------------

def step_pairs() -> None:
    """Пивот через русский перевод: одинаковый перевод + разный уровень."""
    conn = connect()
    with conn:
        conn.execute("DELETE FROM simplify WHERE verified = 0")
        conn.execute(
            """INSERT OR IGNORE INTO simplify
                 (hard_lemma, pos, simple_lemma, level_drop, confidence, verified)
               SELECT h.lemma, h.pos, s.lemma,
                      h.level - s.level,
                      CASE
                        WHEN h.level - s.level >= 2 THEN 0.75
                        ELSE 0.55
                      END,
                      0
               FROM lexicon h
               JOIN lexicon s
                 ON h.translation_ru = s.translation_ru
                AND h.pos = s.pos
                AND s.level < h.level
                AND s.lemma <> h.lemma
               WHERE h.translation_ru IS NOT NULL
                 AND length(h.translation_ru) > 1
                 AND h.pos NOT IN ({})""".format(",".join("?" * len(FUNCTION_POS))),
            tuple(FUNCTION_POS),
        )
    n = conn.execute("SELECT COUNT(*) FROM simplify").fetchone()[0]
    nv = conn.execute("SELECT COUNT(*) FROM simplify WHERE verified=1").fetchone()[0]
    conn.close()
    log(f"пар упрощения: {n} (из них вычитано вручную: {nv})")
    log("ВАЖНО: пары для лемм демо-текстов вычитать глазами и ставить verified=1")


# --------------------------------------------------------------------------
# Статистика
# --------------------------------------------------------------------------

def step_stats() -> None:
    conn = connect()
    total = conn.execute("SELECT COUNT(*) FROM lexicon").fetchone()[0]
    with_tr = conn.execute(
        "SELECT COUNT(*) FROM lexicon WHERE translation_ru IS NOT NULL").fetchone()[0]
    pairs = conn.execute("SELECT COUNT(*) FROM simplify").fetchone()[0]
    print(f"\n  лемм в лексиконе : {total}")
    print(f"  с переводом      : {with_tr}")
    print(f"  пар упрощения    : {pairs}\n")
    print("  распределение по уровням:")
    for lvl, cnt in conn.execute(
            "SELECT level, COUNT(*) FROM lexicon GROUP BY level ORDER BY level"):
        name = {1: "A1", 2: "A2", 3: "B1", 4: "B2", 5: "C1", 6: "C2"}.get(lvl, "?")
        print(f"    {name}  {cnt:>7}  {'█' * min(40, cnt * 40 // max(total, 1))}")
    print()
    conn.close()


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="Наполнение лексикона «Адаптив уку»")
    ap.add_argument("step", choices=[
        "download", "extract", "count", "levels", "translate",
        "pairs", "stats", "all", "export", "seed"])
    ap.add_argument("--limit", type=int, default=15000,
                    help="сколько лемм переводить (этап translate)")
    ap.add_argument("--max-articles", type=int, default=0,
                    help="ограничить число статей (для быстрого прогона)")
    args = ap.parse_args()

    t0 = time.time()
    if args.step == "download":
        step_download()
    elif args.step == "extract":
        step_extract(args.max_articles)
    elif args.step == "count":
        step_count()
    elif args.step == "levels":
        step_levels()
    elif args.step == "export":
        step_export()
    elif args.step == "seed":
        step_levels(ROOT / "data/seeds" / f"wiki-{DUMP_DATE}-frequencies.json.gz")
    elif args.step == "translate":
        step_translate(args.limit)
    elif args.step == "pairs":
        step_pairs()
    elif args.step == "stats":
        step_stats()
    elif args.step == "all":
        step_download()
        step_extract(args.max_articles)
        step_count()
        step_levels()
        step_translate(args.limit)
        step_pairs()
        step_stats()
    log(f"этап «{args.step}» занял {time.time()-t0:.1f} с")


if __name__ == "__main__":
    main()
