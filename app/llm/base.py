"""A deliberately small interface: LLMs never provide lexical facts."""

from typing import Protocol


class LLMUnavailable(RuntimeError):
    """A safe public message and stable reason code, without provider response details."""

    def __init__(self, message: str, *, code: str = "unavailable"):
        super().__init__(message)
        self.message = message
        self.code = code


class LLMRequestRejected(LLMUnavailable):
    """The server is healthy, but this request cannot be used safely."""

    def __init__(self, message: str, *, code: str = "rejected"):
        super().__init__(message, code=code)


class LLMProvider(Protocol):
    async def complete(self, system: str, user: str, *, max_tokens: int = 512, temperature: float = 0.3,
                       json_schema: dict | None = None) -> str: ...

    async def health(self) -> bool: ...
