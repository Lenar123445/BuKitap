"""Access llama-server through the local SSH tunnel."""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from .base import LLMUnavailable


class OpenAICompatProvider:
    def __init__(self, base_url: str, model: str = "local", timeout: float = 60):
        self.base_url = base_url.rstrip("/")
        parsed = urlsplit(self.base_url)
        if parsed.scheme not in ("http", "https") or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("LLM_BASE_URL должен указывать на localhost (SSH-туннель)")
        self.model = model
        self.timeout = float(timeout)

    async def health(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=min(self.timeout, 3.0), trust_env=False) as client:
                response = await client.get(f"{self.base_url}/models")
                return response.status_code == 200
        except httpx.HTTPError:
            return False

    async def complete(self, system: str, user: str, *, max_tokens: int = 512, temperature: float = 0.3,
                       json_schema: dict | None = None) -> str:
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }
        if json_schema is not None:
            body["response_format"] = {"type": "json_object"}
        last_error: Exception | None = None
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
            for _ in range(2):
                try:
                    response = await client.post(f"{self.base_url}/chat/completions", json=body)
                    response.raise_for_status()
                    result = response.json()["choices"][0]["message"]["content"]
                    if not isinstance(result, str) or not result.strip():
                        raise ValueError("Пустой ответ модели")
                    return result.strip()
                except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
                    last_error = exc
        raise LLMUnavailable("Модель временно недоступна") from last_error
