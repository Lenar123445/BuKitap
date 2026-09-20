"""Local Ollama: bounded context, one generation, no hidden thinking tokens."""

from __future__ import annotations

import asyncio
import json
from functools import lru_cache
from urllib.parse import urlsplit

import httpx

from .base import LLMRequestRejected, LLMUnavailable


@lru_cache(maxsize=2)
def _tokenizer(path: str):
    if not path:
        return None
    try:
        from tokenizers import Tokenizer
        return Tokenizer.from_file(path)
    except Exception:
        return None


class OllamaProvider:
    def __init__(self, base_url: str, model: str, timeout: float = 60, *, num_ctx: int = 4096,
                 num_thread: int = 8, num_gpu: int = 0, num_batch: int = 128,
                 keep_alive: str = "30m", transport=None, tokenizer_path: str = ""):
        self.base_url = base_url.rstrip("/")
        parsed = urlsplit(self.base_url)
        if (parsed.scheme not in ("http", "https") or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
                or parsed.username or parsed.password or parsed.path not in ("", "/")):
            raise ValueError("Ollama требует локальный URL без /v1: http://127.0.0.1:11434")
        self.model = model
        self.options = {"num_ctx": num_ctx, "num_thread": num_thread, "num_gpu": num_gpu,
                        "num_batch": num_batch, "top_p": 0.9, "top_k": 20, "repeat_penalty": 1.05}
        self.keep_alive = keep_alive
        self._slot = asyncio.Semaphore(1)
        self.queue_timeout = 2.0
        self.tokenizer_path = tokenizer_path
        self.client = httpx.AsyncClient(base_url=self.base_url, timeout=httpx.Timeout(timeout, connect=3),
                                       trust_env=False, transport=transport,
                                       limits=httpx.Limits(max_connections=3, max_keepalive_connections=2))

    async def health(self) -> bool:
        try:
            response = await self.client.get("/api/tags", timeout=3)
            response.raise_for_status()
            expected = self.model if ":" in self.model else self.model + ":latest"
            return any(m.get("name") in (self.model, expected) for m in response.json().get("models", []))
        except (httpx.HTTPError, ValueError, TypeError):
            return False

    async def complete(self, system: str, user: str, *, max_tokens: int = 512, temperature: float = 0.3,
                       json_schema: dict | None = None, queue_timeout: float | None = None) -> str:
        output_limit = min(max_tokens, 1024)
        # UTF-8 bytes are a conservative upper bound for Qwen's byte-level BPE.
        # Reserve room for chat framing and the full answer; never truncate source text.
        schema_text = json.dumps(json_schema, ensure_ascii=False, separators=(",", ":")) if json_schema is not None else ""
        tokenizer = _tokenizer(self.tokenizer_path)
        input_size = (sum(len(tokenizer.encode(text, add_special_tokens=False).ids) for text in (system,user,schema_text))
                      if tokenizer is not None else len((system + user + schema_text).encode("utf-8")))
        if input_size + output_limit + 256 > self.options["num_ctx"]:
            raise LLMRequestRejected("Выделенный фрагмент слишком длинный для контекста локальной модели. Выделите несколько предложений.",code="context_limit")
        try:
            await asyncio.wait_for(self._slot.acquire(), timeout=self.queue_timeout if queue_timeout is None else queue_timeout)
        except TimeoutError as exc:
            raise LLMRequestRejected("Локальная модель занята подготовкой другого ответа. Повторите упрощение через несколько секунд.",code="busy") from exc
        try:
            body = {"model": self.model, "messages": [{"role": "system", "content": system},
                    {"role": "user", "content": user}], "stream": False, "think": False,"truncate":False,
                    "keep_alive": self.keep_alive,
                    "options": {**self.options, "num_predict": output_limit, "temperature": temperature}}
            if json_schema is not None:
                body["format"] = json_schema
            response = await self.client.post("/api/chat", json=body)
            response.raise_for_status()
            payload = response.json()
            content = payload.get("message", {}).get("content")
            if payload.get("done") is not True or payload.get("done_reason") != "stop":
                raise LLMRequestRejected("Модель не завершила ответ. Попробуйте выделить более короткий фрагмент.",code="incomplete")
            if not isinstance(content, str) or not content.strip():
                raise LLMRequestRejected("Локальная модель вернула пустой ответ. Повторите упрощение.",code="empty_output")
            return content.strip()
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise LLMUnavailable("Ollama временно недоступна") from exc
        finally:
            self._slot.release()

    async def aclose(self):
        await self.client.aclose()
