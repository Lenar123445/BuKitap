#!/usr/bin/env python3
"""CLI: PDF/image/TXT -> per-page JSON using the same pipeline as the app."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.analyze import analyze_text
from app.db import init_db
from app.demo import seed_demo
from app.ingest import extract_pages


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        init_db()
        seed_demo()
        pages = extract_pages(args.file.name, args.file.read_bytes())
        result = {"filename": args.file.name, "pages": [analyze_text(page) for page in pages]}
        text = json.dumps(result, ensure_ascii=False, indent=2)
        if args.output:
            args.output.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Ошибка: {exc}\n")


if __name__ == "__main__":
    main()
