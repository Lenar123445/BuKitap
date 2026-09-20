#!/usr/bin/env python3
"""Report what the cloud mode still needs, before a single paid request is sent.

A missing or rejected key stops the launch. The other rows explain why a perfectly good
answer from the model would still be thrown away by the seven validation gates.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import settings  # noqa: E402


def row(label: str, ready: bool, detail: str) -> bool:
    print(f"  [{'готово' if ready else '  нет '}] {label:<26} {detail}", flush=True)
    return ready


def lexicon_size() -> int:
    from app.db import get_db, init_db

    init_db()
    with get_db() as conn:
        return conn.execute("SELECT COUNT(*) AS n FROM lexicon").fetchone()["n"]


def probe_endpoint() -> tuple[str, str]:
    """One real health request: 'ok', 'rejected' (key, URL or model) or 'unreachable' (network)."""
    from app.llm.cloud import CloudProvider

    try:
        provider = CloudProvider(settings.ai_base_url, settings.ai_model, settings.ai_api_token,
                                 settings.ai_timeout, auth_scheme=settings.ai_auth_scheme,
                                 trust_env=settings.ai_trust_proxy)
    except ValueError as exc:
        return "rejected", str(exc)

    async def check() -> bool:
        try:
            return await provider.health()
        finally:
            await provider.aclose()

    if asyncio.run(check()):
        return "ok", f"{settings.ai_base_url} · {settings.ai_model}"
    if provider.unusable:
        return "rejected", "сервис отверг ключ"
    return "unreachable", "сервис не ответил: сеть или прокси"


def main() -> int:
    from app.adapt import semantic_available
    from app.morph import status as morph_status

    print("Готовность облачного режима:")
    if not row("AI_API_TOKEN", bool(settings.ai_api_token), "ключ внешней модели"):
        print("\nОблачный режим не включён: в .env пустой AI_API_TOKEN.", file=sys.stderr)
        print("Впишите ключ в .env и повторите:  AI_API_TOKEN=<ваш ключ>", file=sys.stderr)
        return 1
    state, detail = probe_endpoint()
    row("эндпоинт и ключ", state == "ok", detail)

    morphology = morph_status()
    apertium = row("Apertium (проверка 1)", morphology.get("mode") == "apertium", morphology.get("message", ""))
    embeddings = row("LaBSE (проверка 5)", settings.embeddings_enabled and semantic_available(),
                     "семантическая проверка упрощений и вопросов")
    words = lexicon_size()
    lexicon = row("словарь (проверка 7)", words >= 1000, f"{words} лемм в lexicon")

    if state == "rejected":
        print("\nСервис не принял настройки: проверьте AI_API_TOKEN, AI_BASE_URL и AI_MODEL в .env.", file=sys.stderr)
        return 1
    if state == "unreachable":
        print("\nСервис не ответил. Приложение стартует в офлайн-режиме и будет пробовать снова каждые 30 секунд.")
    if not apertium:
        print("\nБез Apertium любое упрощение отклоняется проверкой 1 (модель всё равно будет оплачена).")
        print("Починить:  .venv/bin/python scripts/setup_apertium.py")
    if not embeddings:
        print("\nБез эмбеддингов отклоняются все упрощения (проверка 5) и все вопросы от модели.")
        print("Починить:  .venv/bin/python -m pip install -r requirements-embeddings.txt")
        print("           .venv/bin/python scripts/setup_embeddings.py")
        print("           EMBEDDINGS_ENABLED=true в .env")
    if not lexicon:
        print("\nБедный словарь: проверка 7 почти всегда решит, что текст не стал проще.")
        print("Починить:  make seed")
    if state == "ok" and apertium and embeddings and lexicon:
        print("\nВсё на месте. Текст страницы будет отправляться во внешний сервис.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
