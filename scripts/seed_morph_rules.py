#!/usr/bin/env python3
"""
seed_morph_rules.py — загрузка data/morph_rules.tsv в таблицу morph_rules.

    python scripts/seed_morph_rules.py
    python scripts/seed_morph_rules.py --check   # только проверить файл

Таблица используется модулем разбора слова (кнопка «Разбор»). Объяснения
берутся ОТСЮДА, а не из языковой модели — см. SPEC §2, инвариант И2.
"""

from __future__ import annotations

import argparse
import csv
import os
import sqlite3
import sys
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

ROOT = Path(__file__).resolve().parent.parent
TSV = ROOT / "data" / "morph_rules.tsv"
DB_PATH = Path(os.environ.get("DB_PATH", ROOT / "data" / "app.db"))
if not DB_PATH.is_absolute():
    DB_PATH = ROOT / DB_PATH

COLUMNS = ["tag", "category", "title_ru", "title_tt", "allomorphs",
           "explanation_ru", "harmony_note", "example_tt", "example_ru"]


def read_rules() -> list[tuple]:
    if not TSV.exists():
        sys.exit(f"нет файла {TSV}")

    rows: list[tuple] = []
    seen: set[str] = set()
    with TSV.open(encoding="utf-8") as f:
        for lineno, raw in enumerate(f, 1):
            if not raw.strip() or raw.lstrip().startswith("#"):
                continue
            parts = raw.rstrip("\n").split("\t")
            if len(parts) < len(COLUMNS):
                parts += [""] * (len(COLUMNS) - len(parts))
            elif len(parts) > len(COLUMNS):
                sys.exit(f"строка {lineno}: колонок {len(parts)}, "
                         f"ожидается {len(COLUMNS)} — проверьте табуляции")
            tag = parts[0].strip()
            if not tag.startswith("<") or not tag.endswith(">"):
                sys.exit(f"строка {lineno}: тег «{tag}» должен быть в угловых скобках")
            if tag in seen:
                sys.exit(f"строка {lineno}: тег {tag} дублируется")
            seen.add(tag)
            rows.append(tuple(p.strip() for p in parts))
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="только проверить файл")
    args = ap.parse_args()

    rows = read_rules()
    print(f"правил в файле: {len(rows)}")

    missing = [r[0] for r in rows if not r[5]]
    if missing:
        print(f"без объяснения ({len(missing)}): {', '.join(missing)}")

    if args.check:
        return

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    schema = ROOT / "data" / "schema.sql"
    if schema.exists():
        conn.executescript(schema.read_text(encoding="utf-8"))

    with conn:
        conn.executemany(
            f"INSERT INTO morph_rules ({','.join(COLUMNS)}) "
            f"VALUES ({','.join('?' * len(COLUMNS))}) "
            f"ON CONFLICT(tag) DO UPDATE SET "
            + ", ".join(f"{c}=excluded.{c}" for c in COLUMNS[1:]),
            rows,
        )
    n = conn.execute("SELECT COUNT(*) FROM morph_rules").fetchone()[0]
    conn.close()
    print(f"в morph_rules: {n} записей")
    print("НАПОМИНАНИЕ: объяснения должен вычитать носитель языка до защиты.")


if __name__ == "__main__":
    main()
