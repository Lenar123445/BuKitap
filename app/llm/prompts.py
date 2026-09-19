"""Versioned prompts shared with the model setup and adaptation cache."""

from functools import lru_cache
import hashlib

from ..config import ROOT


@lru_cache(maxsize=4)
def prompt(name: str) -> str:
    if name not in {"reader", "simplify", "quiz", "development"}:
        raise ValueError("Unknown prompt")
    return (ROOT / "prompts" / f"{name}-system.txt").read_text(encoding="utf-8").strip()


@lru_cache(maxsize=1)
def prompt_revision() -> str:
    return hashlib.sha256((prompt("simplify") + prompt("quiz")).encode()).hexdigest()[:16]
