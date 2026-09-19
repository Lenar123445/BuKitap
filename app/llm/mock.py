"""Offline, exact-match fixtures. Unknown requests fall back to glosses."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


class MockProvider:
    def __init__(self, fixture_path: Path | None = None):
        path = fixture_path or Path(__file__).resolve().parents[2] / "fixtures" / "llm.json"
        try:
            self.fixtures = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.fixtures = {}

    async def complete(self, system: str, user: str, *, max_tokens: int = 512, temperature: float = 0.3,
                       json_schema: dict | None = None) -> str:
        if not isinstance(self.fixtures, dict):
            return ""
        key = hashlib.sha256((system + "\n" + user).encode()).hexdigest()
        response = self.fixtures.get(key, self.fixtures.get(user, ""))
        return response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)

    async def health(self) -> bool:
        return True
