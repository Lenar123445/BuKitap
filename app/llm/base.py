"""A deliberately small interface: LLMs never provide lexical facts."""

from typing import Protocol


class LLMUnavailable(RuntimeError):
    pass


class LLMRequestRejected(LLMUnavailable):
    """The server is healthy, but this request cannot be used safely."""


class LLMProvider(Protocol):
    async def complete(self, system: str, user: str, *, max_tokens: int = 512, temperature: float = 0.3,
                       json_schema: dict | None = None) -> str: ...

    async def health(self) -> bool: ...
