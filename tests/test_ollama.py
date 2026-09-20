"""Offline checks for the native inference boundary and CPU cache."""
import asyncio
import json

import httpx
import pytest

from app import adapt
from app.llm.base import LLMRequestRejected, LLMUnavailable
from app.llm.factory import ResilientProvider
from app.llm.ollama import OllamaProvider
from app.llm.openai_compat import OpenAICompatProvider


def test_native_chat_disables_thinking_and_preserves_schema():
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
    requests = []
    def handle(request):
        requests.append(request)
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "kitapbu-reader:latest"}]})
        body = json.loads(request.content)
        assert body["think"] is False and body["stream"] is False
        assert body["format"] == schema
        assert body["options"]["num_ctx"] == 4096
        assert body["options"]["num_gpu"] == 16
        assert body["options"]["num_predict"] == 256
        assert body["messages"][1]["content"] == "Китап"
        return httpx.Response(200, json={"done": True, "done_reason": "stop",
                                        "message": {"content": '{"answer":"Китап"}'}})
    async def run():
        provider = OllamaProvider("http://127.0.0.1:11434", "kitapbu-reader", num_gpu=16,
                                  transport=httpx.MockTransport(handle))
        try:
            assert await provider.health()
            assert json.loads(await provider.complete("System", "Китап", max_tokens=256, json_schema=schema))["answer"] == "Китап"
        finally:
            await provider.aclose()
        assert provider.client.is_closed
    asyncio.run(run())
    assert len(requests) == 2


@pytest.mark.parametrize("url", ["https://example.com", "http://192.168.0.150:11434", "http://localhost:11434/v1"])
def test_ollama_cannot_send_reader_text_to_external_host(url):
    with pytest.raises(ValueError):
        OllamaProvider(url, "model")


@pytest.mark.parametrize("url", ["https://api.openai.com/v1", "http://192.168.0.150:8080/v1", "https://example.com"])
def test_openai_compat_cannot_send_reader_text_to_external_host(url):
    # Leaving reader text to a remote host is the job of app/llm/cloud.py, and only behind the toggle.
    with pytest.raises(ValueError):
        OpenAICompatProvider(url, "model")


def test_missing_model_is_not_reported_healthy():
    async def run():
        provider = OllamaProvider("http://localhost:11434", "missing",
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"models": [{"name": "another:latest"}]})))
        try:
            assert not await provider.health()
        finally:
            await provider.aclose()
    asyncio.run(run())


def test_truncated_output_and_oversized_input_keep_original_without_marking_server_offline():
    calls = []
    def handle(request):
        calls.append(request.url.path)
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "model:latest"}]})
        return httpx.Response(200, json={"done": True, "done_reason": "length", "message": {"content": "Incomplete"}})
    async def run():
        primary = OllamaProvider("http://localhost:11434", "model", transport=httpx.MockTransport(handle))
        provider = ResilientProvider(primary)
        try:
            assert await provider.complete("system", "short source") == ""
            assert not provider.offline
            assert await provider.complete("system", "ө" * 5000) == ""
            assert not provider.offline
        finally:
            await provider.aclose()
    asyncio.run(run())
    assert calls == ["/api/tags", "/api/chat"]


def test_busy_request_is_bounded_and_cancelled_generation_releases_slot():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0
        async def handle(request):
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"done": True, "done_reason": "stop", "message": {"content": "Китап"}})
        provider = OllamaProvider("http://localhost:11434", "model", transport=httpx.MockTransport(handle))
        provider.queue_timeout = .01
        first = asyncio.create_task(provider.complete("s", "u"))
        try:
            await entered.wait()
            with pytest.raises(LLMRequestRejected):
                await provider.complete("s", "u")
            assert calls == 1
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            release.set()
            assert await provider.complete("s", "u") == "Китап"
        finally:
            first.cancel()
            await provider.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("reason", ["busy", "context_limit", "incomplete"])
def test_foreground_errors_keep_their_reason_without_disabling_background_fallback(reason):
    class RejectingPrimary:
        async def health(self):
            return True

        async def complete(self, system, user, **options):
            assert "raise_on_error" not in options  # Wrapper policy is not part of the model API.
            raise LLMRequestRejected("Запрос пока нельзя выполнить.", code=reason)

    async def run():
        provider = ResilientProvider(RejectingPrimary())
        with pytest.raises(LLMRequestRejected) as failure:
            await provider.complete("system", "user", raise_on_error=True)
        assert failure.value.code == reason
        assert failure.value.message == str(failure.value)
        assert not provider.offline
        assert await provider.complete("system", "user") == ""
        assert not provider.offline

    asyncio.run(run())


def test_foreground_unexpected_error_is_sanitized_and_health_failure_is_explicit():
    class BrokenPrimary:
        async def health(self):
            return True

        async def complete(self, *args, **kwargs):
            raise RuntimeError("secret-token-in-provider-response")

    async def run():
        provider = ResilientProvider(BrokenPrimary())
        with pytest.raises(LLMUnavailable) as failure:
            await provider.complete("system", "user", raise_on_error=True)
        assert failure.value.code == "unavailable"
        assert "secret-token" not in str(failure.value)
        assert provider.offline
        with pytest.raises(LLMUnavailable) as unavailable:
            await provider.complete("system", "user", raise_on_error=True)
        assert unavailable.value.code == "unavailable"
        assert await provider.complete("system", "user") == ""

    asyncio.run(run())


def test_foreground_can_wait_for_the_current_quiz_without_changing_background_timeout():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        generation_order = []

        async def handle(request):
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "model:latest"}]})
            source = json.loads(request.content)["messages"][1]["content"]
            generation_order.append(source)
            if source == "background quiz":
                entered.set()
                await release.wait()
            return httpx.Response(200, json={"done": True, "done_reason": "stop", "message": {"content": source}})

        primary = OllamaProvider("http://localhost:11434", "model", transport=httpx.MockTransport(handle))
        primary.queue_timeout = .001
        provider = ResilientProvider(primary)
        background = asyncio.create_task(primary.complete("system", "background quiz"))
        try:
            await entered.wait()
            asyncio.get_running_loop().call_later(.02, release.set)
            result = await provider.complete("system", "selected word", raise_on_error=True, wait_for_slot=.5)
            assert result == "selected word"
            assert await background == "background quiz"
            assert generation_order == ["background quiz", "selected word"]
            assert primary.queue_timeout == .001
        finally:
            release.set()
            await background
            await provider.aclose()

    asyncio.run(run())


def test_repeated_text_embeddings_are_cached_by_model(monkeypatch):
    batches = []
    class Encoder:
        def encode(self, texts, **kwargs):
            batches.append(texts)
            return [[1.0, 0.0] for _ in texts]
    monkeypatch.setattr(adapt.settings, "embeddings_enabled", True)
    monkeypatch.setattr(adapt.settings, "embedding_model", "test-model")
    monkeypatch.setattr(adapt, "_local_encoder", lambda name: Encoder())
    monkeypatch.setattr(adapt, "_vector_cache", adapt.OrderedDict())
    assert len(adapt.embedding_vectors(["source", "candidate", "source"])) == 3
    assert len(adapt.embedding_vectors(["source", "other"])) == 2
    assert batches == [["source", "candidate"], ["other"]]
    monkeypatch.setattr(adapt.settings, "embedding_model", "different-model")
    adapt.embedding_vectors(["source"])
    assert batches[-1] == ["source"]


def test_installed_tokenizer_allows_cyrillic_input_that_byte_budget_falsely_rejected(monkeypatch):
    from types import SimpleNamespace
    from app.llm import ollama
    counts=[]
    class Tokenizer:
        def encode(self,text,**kwargs):
            counts.append(text)
            return SimpleNamespace(ids=[0]*100)
    monkeypatch.setattr(ollama,'_tokenizer',lambda path: Tokenizer())
    source='Китап ' * 800
    def response(request):
        body=json.loads(request.content)
        assert body['messages'][1]['content']==source
        assert body['truncate'] is False
        return httpx.Response(200,json={'done':True,'done_reason':'stop','message':{'content':'Китап'}})
    async def run():
        provider=OllamaProvider('http://localhost:11434','model',tokenizer_path='local',transport=httpx.MockTransport(response))
        try:
            assert await provider.complete('System',source)=='Китап'
        finally:
            await provider.aclose()
    asyncio.run(run())
    assert source in counts


def test_token_budget_reserves_room_for_the_complete_answer(monkeypatch):
    from types import SimpleNamespace
    from app.llm import ollama
    class Tokenizer:
        def encode(self,text,**kwargs):
            return SimpleNamespace(ids=[0]*4000 if text else [])
    monkeypatch.setattr(ollama,'_tokenizer',lambda path: Tokenizer())
    async def run():
        provider=OllamaProvider('http://localhost:11434','model',tokenizer_path='local')
        try:
            with pytest.raises(LLMRequestRejected) as error:
                await provider.complete('','long text',max_tokens=512)
            assert error.value.code=='context_limit'
        finally:
            await provider.aclose()
    asyncio.run(run())
