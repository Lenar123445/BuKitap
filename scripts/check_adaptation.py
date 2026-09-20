#!/usr/bin/env python3
"""Local end-to-end adaptation diagnostic without the browser.

Run after configuring .env.  The script separates four questions:
1) is the selected LLM reachable,
2) is full morphology available,
3) are semantic embeddings available,
4) does the real adaptation pipeline validate a generated simplification.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import adapt, morph  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import get_db, init_db  # noqa: E402
from app.llm.factory import effective_model, effective_provider, get_provider, provider_status  # noqa: E402

DEFAULT_TEXT = "Бу гаять зур һәм әһәмиятле китап булган."


def database_stats() -> tuple[int, int, int]:
    init_db()
    with get_db() as conn:
        lexicon = conn.execute("SELECT COUNT(*) FROM lexicon").fetchone()[0]
        simple = conn.execute("SELECT COUNT(*) FROM simple_words").fetchone()[0]
        approved = conn.execute("SELECT COUNT(*) FROM lexicon WHERE mapping_status='approved'").fetchone()[0]
    return lexicon, simple, approved


async def main_async(text: str) -> int:
    print("KITAPBU adaptation diagnostic")
    print(f"provider configured : {effective_provider()}")
    print(f"model               : {effective_model()}")
    print(f"base URL            : {settings.ai_base_url if effective_provider() == 'cloud' else settings.llm_base_url}")
    print(f"morphology          : {morph.status()}")
    print(f"embeddings enabled  : {settings.embeddings_enabled}")
    print(f"embeddings ready    : {adapt.semantic_available()}")
    lexicon, simple, approved = database_stats()
    print(f"lexicon/simple/map  : {lexicon}/{simple}/{approved}")

    provider = get_provider()
    healthy = await provider.health()
    print(f"LLM health          : {'OK' if healthy else 'OFFLINE'}")
    print(f"public status       : {provider_status()}")
    if not healthy:
        print("\nThe local model is not reachable. For Ollama check:")
        print("  curl http://127.0.0.1:11434/api/tags")
        print("  ollama list")
        print("  ollama run kitapbu-reader --think=false")
        return 2

    # First isolate inference from our seven validation gates.
    try:
        raw = await provider.primary.complete(
            "Return only a shorter, simpler Tatar Cyrillic sentence. Preserve the meaning.",
            f"Source text: {text}",
            max_tokens=160,
            temperature=0.0,
        )
        print(f"\nraw model output     : {raw}")
    except Exception as exc:
        print(f"\nRaw model request failed: {type(exc).__name__}: {exc}")
        return 3

    state = {"level": 2.0, "rate_concrete": 0.5, "rate_gist": 0.5, "rate_grammar": 0.5}
    result = await adapt.adapt_text(text, state)
    print("\nfull adaptation")
    print(f"  validated          : {result['validated']}")
    print(f"  fail_stage         : {result.get('fail_stage')}")
    print(f"  mode               : {result.get('mode')}")
    print(f"  message            : {result.get('message')}")
    print(f"  output             : {result.get('text')}")
    if result["validated"]:
        print("\nSUCCESS: local generation and all validation gates work.")
        return 0
    print("\nThe LLM itself works, but the generated text failed a validation gate.")
    print("Stage 1=morphology/unknown words, 2=forbidden hard lemma, 3=numbers, 4=names,")
    print("5=semantic embeddings, 6=length change, 7=difficulty did not decrease enough.")
    return 4


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--text", default=DEFAULT_TEXT, help="Tatar text to simplify")
    args = parser.parse_args()
    return asyncio.run(main_async(args.text))


if __name__ == "__main__":
    raise SystemExit(main())
