"""Provider selection, health caching and transparent offline recovery."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ..config import settings
from .base import LLMProvider, LLMRequestRejected
from .mock import MockProvider
from .openai_compat import OpenAICompatProvider
from .ollama import OllamaProvider


class ResilientProvider:
    def __init__(self, primary: LLMProvider | None = None):
        self.mock = MockProvider()
        self.primary = primary
        self.offline = True
        self.last_check = float("-inf")
        self._lock = asyncio.Lock()

    async def health(self) -> bool:
        if self.primary is None:
            return False
        if time.monotonic() - self.last_check >= 30:
            async with self._lock:
                if time.monotonic() - self.last_check >= 30:
                    try:
                        self.offline = not await self.primary.health()
                    except Exception:
                        self.offline = True
                    self.last_check = time.monotonic()
        return not self.offline

    async def complete(self, system: str, user: str, *, max_tokens: int = 512, temperature: float = 0.3,
                       json_schema: dict | None = None) -> str:
        if await self.health():
            try:
                return await self.primary.complete(system, user, max_tokens=max_tokens, temperature=temperature,
                                                   json_schema=json_schema)
            except LLMRequestRejected:
                pass  # Busy/oversized/incomplete does not mean the server went offline.
            except Exception:
                self.offline = True
                self.last_check = time.monotonic()
        return await self.mock.complete(system, user, max_tokens=max_tokens, temperature=temperature,
                                        json_schema=json_schema)

    async def aclose(self):
        if self.primary is not None and hasattr(self.primary, "aclose"):
            await self.primary.aclose()


_provider: ResilientProvider | None = None
_provider_key: tuple[Any, ...] | None = None


def get_provider() -> ResilientProvider:
    global _provider, _provider_key
    key = (settings.llm_provider, settings.llm_base_url, settings.llm_model, settings.llm_timeout,
           settings.ollama_num_ctx, settings.ollama_num_thread, settings.ollama_num_gpu,
           settings.ollama_num_batch, settings.ollama_keep_alive)
    if _provider is None or key != _provider_key:
        primary = None
        if settings.llm_provider == "ollama":
            primary = OllamaProvider(settings.llm_base_url, settings.llm_model, settings.llm_timeout,
                                     num_ctx=settings.ollama_num_ctx, num_thread=settings.ollama_num_thread,
                                     num_gpu=settings.ollama_num_gpu, num_batch=settings.ollama_num_batch,
                                     keep_alive=settings.ollama_keep_alive)
        if settings.llm_provider in ("openai_compat", "openai", "llama"):
            try:
                primary = OpenAICompatProvider(settings.llm_base_url, settings.llm_model, settings.llm_timeout)
            except ValueError:
                primary = None
        _provider = ResilientProvider(primary)
        _provider_key = key
    return _provider


def provider_status() -> dict[str, Any]:
    provider = get_provider()
    return {"provider": "mock" if provider.offline else settings.llm_provider, "offline": provider.offline,
            "model": settings.llm_model,
            "configured_provider": settings.llm_provider,
            "message": "Упрощение работает в офлайн-режиме" if provider.offline else "Модель подключена"}


async def close_provider():
    global _provider, _provider_key
    if _provider is not None:
        await _provider.aclose()
    _provider = None
    _provider_key = None
