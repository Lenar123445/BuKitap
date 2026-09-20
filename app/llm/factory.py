"""Provider selection, health caching and transparent offline recovery."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from typing import Any
from urllib.parse import urlsplit

from ..config import settings
from .base import LLMProvider, LLMRequestRejected, LLMUnavailable
from .cloud import CloudProvider
from .mock import MockProvider
from .openai_compat import OpenAICompatProvider
from .ollama import OllamaProvider

logger = logging.getLogger("kitapbu")


def ai_active() -> bool:
    """The external model needs both the launch toggle and a token; either alone stays local."""
    return bool(settings.ai_token_active and settings.ai_api_token)


def effective_provider() -> str:
    return "cloud" if ai_active() else settings.llm_provider


def effective_model() -> str:
    return settings.ai_model if ai_active() else settings.llm_model


def ai_host() -> str | None:
    """Endpoint identity for cache keys; a malformed URL means offline, never a 500 on the page."""
    if not ai_active():
        return None
    try:
        return urlsplit(settings.ai_base_url).hostname
    except ValueError:
        return None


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
                       json_schema: dict | None = None, raise_on_error: bool = False,
                       wait_for_slot: float | None = None) -> str:
        """Foreground adaptation can inspect failures; other callers retain offline fixtures.

        Error state stays on this request, not a shared last_error field: a background
        quiz and a reader's selection may fail for different reasons at the same time.
        """
        if await self.health():
            try:
                queue_options = ({"queue_timeout": wait_for_slot}
                                 if wait_for_slot is not None and isinstance(self.primary, OllamaProvider) else {})
                return await self.primary.complete(system, user, max_tokens=max_tokens, temperature=temperature,
                                                   json_schema=json_schema, **queue_options)
            except LLMRequestRejected:
                if raise_on_error:
                    raise  # Busy/oversized/incomplete does not mean the server went offline.
            except LLMUnavailable:
                self.offline = True
                self.last_check = time.monotonic()
                if raise_on_error:
                    raise
            except Exception as exc:
                self.offline = True
                self.last_check = time.monotonic()
                if raise_on_error:
                    # Never expose a URL, token or raw response from an unexpected provider error.
                    raise LLMUnavailable("Модель временно недоступна.") from exc
        elif raise_on_error:
            raise LLMUnavailable("Модель недоступна. Показан оригинал с подсказками.")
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
           settings.ollama_num_batch, settings.ollama_keep_alive,
           settings.ollama_tokenizer_path,
           settings.ai_token_active, settings.ai_base_url, settings.ai_model,
           settings.ai_auth_scheme, settings.ai_timeout, settings.ai_provider_sort,
           # A fingerprint, never the token: this key is a module global and lands in tracebacks.
           hashlib.sha256(settings.ai_api_token.encode()).hexdigest()[:12])
    if _provider is None or key != _provider_key:
        primary = None
        if ai_active():
            try:
                primary = CloudProvider(settings.ai_base_url, settings.ai_model, settings.ai_api_token,
                                        settings.ai_timeout, auth_scheme=settings.ai_auth_scheme,
                                        trust_env=settings.ai_trust_proxy, provider_sort=settings.ai_provider_sort)
            except ValueError as exc:
                logger.warning("Cloud model is enabled but unusable, staying offline: %s", exc)
        elif settings.llm_provider == "ollama":
            primary = OllamaProvider(settings.llm_base_url, settings.llm_model, settings.llm_timeout,
                                     num_ctx=settings.ollama_num_ctx, num_thread=settings.ollama_num_thread,
                                     num_gpu=settings.ollama_num_gpu, num_batch=settings.ollama_num_batch,
                                     keep_alive=settings.ollama_keep_alive,tokenizer_path=settings.ollama_tokenizer_path)
        elif settings.llm_provider in ("openai_compat", "openai", "llama"):
            try:
                primary = OpenAICompatProvider(settings.llm_base_url, settings.llm_model, settings.llm_timeout)
            except ValueError:
                primary = None
        _provider = ResilientProvider(primary)
        _provider_key = key
    return _provider


def provider_status() -> dict[str, Any]:
    """Public: this dict reaches GET /api/status and every template, so it never carries the token."""
    provider = get_provider()
    # The warning follows the configuration, not the last health probe: in a cloud session the
    # next successful probe starts sending text again, so the reader must see it the whole time.
    external = ai_active()
    if external and provider.offline:
        message = "Внешняя модель настроена, сейчас недоступна · работает офлайн-режим."
    elif external:
        message = "Внешняя модель · текст страницы отправляется в сторонний сервис."
    elif provider.offline:
        message = "Офлайн-режим · читаем со словарными и грамматическими подсказками."
    else:
        message = "Модель подключена"
    return {"provider": "mock" if provider.offline else effective_provider(), "offline": provider.offline,
            "model": effective_model(), "external": external,
            "configured_provider": effective_provider(), "message": message}


async def close_provider():
    global _provider, _provider_key
    if _provider is not None:
        await _provider.aclose()
    _provider = None
    _provider_key = None
