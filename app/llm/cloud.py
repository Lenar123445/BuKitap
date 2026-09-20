"""The one channel that leaves this machine: an external OpenAI-compatible endpoint.

Enabled only by AI_TOKEN_ACTIVE together with a non-empty AI_API_TOKEN, so the localhost
guarantee of ollama.py and openai_compat.py stays intact for every other configuration.
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit

import httpx

from .base import LLMRequestRejected, LLMUnavailable

logger = logging.getLogger("kitapbu")

SCHEMA_STRICT, SCHEMA_OBJECT, SCHEMA_NONE = 0, 1, 2
# OpenRouter's own enum for picking among a model's endpoints. An unknown value is worse than none:
# the service may reject every request with a 400 that health() never sees, or ignore it silently.
PROVIDER_SORTS = ("price", "throughput", "latency")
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


def _rejects_the_model(response: httpx.Response) -> bool:
    """A wrong AI_MODEL or an empty balance will not fix itself between two paragraphs."""
    message = _error_message(response)
    if response.status_code == 402:
        # OpenRouter also uses 402 for a transient in-flight budget limit; that one may pass later.
        return "in-flight" not in message and "in_flight" not in message
    if response.status_code == 404:
        return True
    return response.status_code == 400 and "model" in message and any(
        phrase in message for phrase in ("not found", "does not exist", "not a valid", "unknown"))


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
                 auth_scheme: str = "Bearer", trust_env: bool = False, transport=None, provider_sort: str = ""):
        self.base_url = base_url.rstrip("/")
        parsed = urlsplit(self.base_url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("AI_BASE_URL должен быть https-адресом внешнего сервиса")
        # OpenRouter routes to the cheapest of ~25 endpoints unless told otherwise; measured on
        # deepseek-v4-flash, "latency" turned a 12.7 s median paragraph into 3.0 s. The field is
        # OpenRouter's own, so other OpenAI-compatible services never see it.
        host = parsed.hostname.lower()
        sort = (provider_sort or "").strip().lower()
        if sort and sort not in PROVIDER_SORTS:
            logger.warning("AI_PROVIDER_SORT=%r is not one of %s; the endpoint is left to the service",
                           provider_sort, ", ".join(PROVIDER_SORTS))
            sort = ""
        self._provider_sort = sort if host == "openrouter.ai" or host.endswith(".openrouter.ai") else ""
        if not token:
            raise ValueError("AI_API_TOKEN пуст: облачный режим не включается")
        if not model:
            raise ValueError("AI_MODEL пуст: укажите имя модели")
        self.model = model
        self.auth_scheme = auth_scheme or "Bearer"
        self._token = token
        self._unusable: str | None = None
        self._schema_level = SCHEMA_STRICT
        self._reasoning_off = True
        self._slot = asyncio.Semaphore(2)
        # Off by default, like the local providers: a proxy must not silently carry reader text.
        # AI_TRUST_PROXY opts in explicitly where the service geo-blocks the direct address.
        self.client = httpx.AsyncClient(
            base_url=self.base_url, timeout=httpx.Timeout(timeout, connect=5), trust_env=trust_env,
            transport=transport, headers={"Authorization": f"{self.auth_scheme} {token}"},
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2))

    @property
    def unusable(self) -> str | None:
        """Why this provider gave up for the rest of the process, or None while it still works."""
        return self._unusable

    def _give_up(self, reason: str) -> LLMUnavailable:
        """Sticky: health() stays False, so no further paragraph pays for a doomed request."""
        if self._unusable is None:
            self._unusable = reason
            logger.warning("Cloud model %s is unusable until restart: %s", self.model, reason)
        return LLMUnavailable("Внешняя модель недоступна")

    def _body(self, system: str, user: str, max_tokens: int, temperature: float, json_schema: dict | None) -> dict:
        body = {"model": self.model, "stream": False, "max_tokens": max_tokens, "temperature": temperature,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if self._reasoning_off:
            # Reasoning tokens are billed against max_tokens and would leave content empty.
            # Two spellings on purpose: Google's OpenAI layer reads reasoning_effort, while
            # OpenRouter does not expose it for Gemini 2.5 and reads the reasoning object.
            body["reasoning_effort"] = "none"
            body["reasoning"] = {"enabled": False}
        if self._provider_sort:
            body["provider"] = {"sort": self._provider_sort}
        if json_schema is not None and self._schema_level == SCHEMA_STRICT:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "answer", "strict": True, "schema": _strict_schema(json_schema)}}
        elif json_schema is not None and self._schema_level == SCHEMA_OBJECT:
            body["response_format"] = {"type": "json_object"}
        return body

    def _narrow(self, response: httpx.Response, json_schema: dict | None) -> bool:
        """Drop one optional feature after a 400. False when nothing is left to drop.

        A model that mandates reasoning says so ("Reasoning is mandatory for this endpoint"),
        and only that complaint may switch reasoning back on: a hybrid model such as DeepSeek
        thinks by default and spends the whole max_tokens on it, so an unrelated 400 must not
        cost the switch for the rest of the process.
        """
        if self._reasoning_off and "reasoning" in _error_message(response):
            self._reasoning_off = False
            return True
        if json_schema is not None and self._schema_level < SCHEMA_NONE:
            self._schema_level += 1
            return True
        return False

    async def health(self) -> bool:
        if self._unusable:
            return False
        try:
            # Some gateways serve /models without checking the credential, so a bad key could
            # look healthy; OpenRouter's /key needs it. Services without that route (Google
            # answers 404) fall back to /models, which they do protect.
            response = await self.client.get("/key", timeout=5)
            if response.status_code not in (200, 401, 403):
                response = await self.client.get("/models", timeout=5)
        except httpx.HTTPError:
            return False
        if _rejects_the_key(response):
            self._give_up("the API key was rejected")
            return False
        return response.status_code == 200

    async def complete(self, system: str, user: str, *, max_tokens: int = 512, temperature: float = 0.3,
                       json_schema: dict | None = None) -> str:
        if self._unusable:
            raise LLMUnavailable("Внешняя модель недоступна")
        async with self._slot:
            # The reasoning switch and two schema rungs can be refused one at a time, so four
            # attempts is the ceiling. A 400 is not billed, and the narrowing is remembered.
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
                    raise self._give_up("the API key was rejected")
                if _rejects_the_model(response):
                    raise self._give_up(f"the service answered {response.status_code} for this model")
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
            payload = response.json()
            choice = payload["choices"][0]
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMUnavailable("Внешняя модель вернула неожиданный ответ") from None
        content = (choice.get("message") or {}).get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
        details = (payload.get("usage") or {}).get("completion_tokens_details") or {}
        if choice.get("finish_reason") == "length" or details.get("reasoning_tokens"):
            # Hidden reasoning ate the whole max_tokens budget; that repeats on every paragraph,
            # each one billed, while the health probe keeps reporting the service as fine.
            raise self._give_up("reasoning consumed the whole max_tokens budget and left no answer")
        raise LLMRequestRejected("Внешняя модель вернула пустой ответ")

    async def aclose(self):
        await self.client.aclose()
