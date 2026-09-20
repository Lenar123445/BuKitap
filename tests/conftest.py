"""Isolation shared by every test: no developer token, no real socket, no cached provider.

app/config.py loads .env at import time, so without this a filled-in AI_API_TOKEN would
reach the health loop and spend real money during a test run.
"""

from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import settings
from app.llm import factory
from app import demo_adaptation


@pytest.fixture(autouse=True)
def _no_demo_wait(monkeypatch):
    monkeypatch.setattr(demo_adaptation, "thinking_delay", AsyncMock())


@pytest.fixture(autouse=True)
def _no_cloud_credentials(monkeypatch):
    monkeypatch.setattr(settings, "ai_token_active", False)
    monkeypatch.setattr(settings, "ai_api_token", "")
    monkeypatch.setattr(settings, "morph_provider", "apertium")
    monkeypatch.setattr(settings, "ocr_provider", "tesseract")
    factory._provider = None
    factory._provider_key = None
    yield
    factory._provider = None
    factory._provider_key = None


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    """TestClient runs over the ASGI transport and fakes use MockTransport; only real egress fails."""

    async def refuse(self, request):
        raise AssertionError(f"test attempted a real network call: {request.url}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    def refuse_sync(self, request):
        raise AssertionError(f"test attempted a real network call: {request.url}")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse_sync)
