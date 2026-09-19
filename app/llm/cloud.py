"""The one channel that leaves this machine: an external OpenAI-compatible endpoint.

Enabled only by AI_TOKEN_ACTIVE together with a non-empty AI_API_TOKEN, so the localhost
guarantee of ollama.py and openai_compat.py stays intact for every other configuration.
"""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

import httpx

from .base import LLMRequestRejected, LLMUnavailable

SCHEMA_STRICT, SCHEMA_OBJECT, SCHEMA_NONE = 0, 1, 2
UNSUPPORTED_BY_STRICT_SCHEMA = ("minItems", "maxItems", "uniqueItems", "contains", "minContains", "maxContains")


def _error_message(response: httpx.Response) -> str:
    try:
        return str((response.json().get("error") or {}).get("message", "")).lower()
    except (ValueError, AttributeError, TypeError):
        return ""


def _rejects_the_key(response: httpx.Response) -> bool:
    """Gemini answers a bad key with 400 "Please pass a valid API key", not with 401."""
    if response.status_code in (401, 403):
        return True
    if response.status_code != 400:
        return False
    message = _error_message(response)
    return "api key" in message or "api_key" in message


def _strict_schema(schema: dict) -> dict:
    """Gemini accepts count keywords, OpenAI strict mode rejects them; one body has to suit both.

    Nothing is lost: quiz.py caps the candidates and validates every question on its own.
    """
    if not isinstance(schema, dict):
        return schema
    return {key: _strict_schema(value) if isinstance(value, dict) else
            [_strict_schema(item) for item in value] if isinstance(value, list) else value
            for key, value in schema.items() if key not in UNSUPPORTED_BY_STRICT_SCHEMA}


class CloudProvider:
    def __init__(self, base_url: str, model: str, token: str, timeout: float = 60, *,
                 auth_scheme: str = "Bearer", transport=None):
        self.base_url = base_url.rstrip("/")
        parsed = urlsplit(self.base_url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("AI_BASE_URL должен быть https-адресом внешнего сервиса")
        if not token:
            raise ValueError("AI_API_TOKEN пуст: облачный режим не включается")
        if not model:
            raise ValueError("AI_MODEL пуст: укажите имя модели")
        self.model = model
        self.auth_scheme = auth_scheme or "Bearer"
        self._token = token
        self._auth_failed = False
        self._schema_level = SCHEMA_STRICT
        self._reasoning_off = True
        self._slot = asyncio.Semaphore(2)
        # trust_env stays off, like the local providers: a proxy must not silently carry reader text.
        self.client = httpx.AsyncClient(
            base_url=self.base_url, timeout=httpx.Timeout(timeout, connect=5), trust_env=False,
            transport=transport, headers={"Authorization": f"{self.auth_scheme} {token}"},
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2))

    def _body(self, system: str, user: str, max_tokens: int, temperature: float, json_schema: dict | None) -> dict:
        body = {"model": self.model, "stream": False, "max_tokens": max_tokens, "temperature": temperature,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if self._reasoning_off:
            # Reasoning tokens are billed against max_tokens and would leave content empty.
            # Two spellings on purpose: Google's OpenAI layer reads reasoning_effort, while
            # OpenRouter does not expose it for Gemini 2.5 and reads the reasoning object.
            body["reasoning_effort"] = "none"
            body["reasoning"] = {"enabled": False}
        if json_schema is not None and self._schema_level == SCHEMA_STRICT:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "answer", "strict": True, "schema": _strict_schema(json_schema)}}
        elif json_schema is not None and self._schema_level == SCHEMA_OBJECT:
            body["response_format"] = {"type": "json_object"}
        return body

    def _narrow(self, response: httpx.Response, json_schema: dict | None) -> bool:
        """Drop one optional feature after a 400. False when nothing is left to drop.

        A model that mandates reasoning says so ("Reasoning is mandatory for this endpoint"),
        so the usual case needs no guessing and the schema survives.
        """
        if self._reasoning_off and "reasoning" in _error_message(response):
            self._reasoning_off = False
            return True
        if json_schema is not None and self._schema_level < SCHEMA_NONE:
            self._schema_level += 1
            return True
        if self._reasoning_off:
            self._reasoning_off = False
            return True
        return False

    async def health(self) -> bool:
        if self._auth_failed:
            return False
        try:
            response = await self.client.get("/models", timeout=5)
        except httpx.HTTPError:
            return False
        if _rejects_the_key(response):
            # Sticky: a wrong key will not fix itself, and every probe costs quota.
            self._auth_failed = True
            return False
        return response.status_code == 200

    async def complete(self, system: str, user: str, *, max_tokens: int = 512, temperature: float = 0.3,
                       json_schema: dict | None = None) -> str:
        if self._auth_failed:
            raise LLMUnavailable("Ключ внешней модели отклонён")
        async with self._slot:
            # Three features can be refused one at a time, so four attempts is the ceiling.
            # A 400 is not billed, and the narrowing is remembered for the rest of the process.
            for attempt in range(4):
                body = self._body(system, user, max_tokens, temperature, json_schema)
                try:
                    response = await self.client.post("/chat/completions", json=body)
                except httpx.HTTPError:
                    if attempt == 0:
                        continue
                    # `from None`: an httpx error can quote the request, and nothing about it is logged.
                    raise LLMUnavailable("Внешняя модель недоступна") from None
                if _rejects_the_key(response):
                    self._auth_failed = True
                    raise LLMUnavailable("Ключ внешней модели отклонён")
                # Only a shape complaint may narrow the request; a key error must not degrade it.
                if response.status_code == 400 and self._narrow(response, json_schema):
                    continue
                if response.status_code in (408, 429) or response.status_code >= 500:
                    if attempt == 0 and await self._wait(response):
                        continue
                    raise LLMUnavailable(f"Внешняя модель вернула {response.status_code}")
                if response.status_code >= 400:
                    raise LLMRequestRejected(f"Внешняя модель отклонила запрос: {response.status_code}")
                return self._content(response)
        raise LLMUnavailable("Внешняя модель недоступна")

    async def _wait(self, response: httpx.Response) -> bool:
        """Honour Retry-After, but only a pause short enough to stay inside the request budget."""
        header = response.headers.get("Retry-After", "")
        delay = float(header) if header.replace(".", "", 1).isdigit() else 1.0
        if delay > 5:
            return False
        await asyncio.sleep(delay)
        return True

    def _content(self, response: httpx.Response) -> str:
        try:
            choice = response.json()["choices"][0]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMUnavailable("Внешняя модель вернула неожиданный ответ") from None
        content = (choice.get("message") or {}).get("content")
        if not isinstance(content, str) or not content.strip():
            # An exhausted budget is this request's problem; the service itself is healthy.
            raise LLMRequestRejected("Внешняя модель вернула пустой ответ")
        return content.strip()

    async def aclose(self):
        await self.client.aclose()
