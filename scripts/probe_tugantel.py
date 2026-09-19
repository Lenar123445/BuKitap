from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.tugantel import analyze_raw, TugantelError

def main() -> int:
    text = " ".join(sys.argv[1:]).strip()

    if not text:
        text = "Китапларыбызда матур рәсемнәр бар."

    print("TEXT:")
    print(text)
    print()

    try:
        payload = analyze_raw(text)
    except TugantelError as exc:
        print("ERROR:")
        print(exc)
        return 1

    print("RAW RESPONSE:")
    print(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
        )
    )

    return 0

if __name__ == "__main__":
    raise SystemExit(main())