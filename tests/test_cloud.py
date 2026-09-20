"""Cloud fallback: the wire shape, the secret and the failure classes."""
import asyncio
import json
import logging
import traceback

import httpx
import pytest

from app.config import Settings, settings
from app.llm import factory
from app.llm.base import LLMRequestRejected, LLMUnavailable
from app.llm.cloud import SCHEMA_STRICT, CloudProvider
from app.llm.factory import ResilientProvider

TOKEN = "test-secret-token"
SCHEMA = {"type": "object", "properties": {"questions": {"type": "array", "minItems": 2, "maxItems": 2,
          "items": {"type": "string"}}}, "required": ["questions"]}


def answer(content="Китап", **extra):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}], **extra})


def cloud(handle, **kwargs):
    return CloudProvider("https://service.example/v1", kwargs.pop("model", "test-model"),
                         kwargs.pop("token", TOKEN), transport=httpx.MockTransport(handle), **kwargs)


def test_cloud_request_carries_the_token_in_a_header_and_never_in_the_url():
    requests = []

    def handle(request):
        requests.append(request)
        body = json.loads(request.content)
        assert body["model"] == "test-model" and body["stream"] is False
        assert body["messages"][0]["role"] == "system" and body["messages"][1]["content"] == "Китап"
        assert body["max_tokens"] == 256 and body["temperature"] == 0.2
        # Both spellings: Google's layer reads one, OpenRouter the other.
        assert body["reasoning_effort"] == "none" and body["reasoning"] == {"enabled": False}
        return answer()

    async def run():
        provider = cloud(handle)
        try:
            assert await provider.complete("System", "Китап", max_tokens=256, temperature=0.2) == "Китап"
        finally:
            await provider.aclose()

    asyncio.run(run())
    assert requests[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in str(requests[0].url)
    assert requests[0].url.path.endswith("/v1/chat/completions")


def test_an_alternative_service_can_use_its_own_authorisation_scheme():
    captured = []

    async def run():
        provider = cloud(lambda request: captured.append(request) or answer(), auth_scheme="Api-Key")
        try:
            await provider.complete("s", "u")
        finally:
            await provider.aclose()

    asyncio.run(run())
    assert captured[0].headers["authorization"] == f"Api-Key {TOKEN}"


def test_a_rejected_key_is_not_repeated_in_the_error_or_the_log(caplog):
    caplog.set_level(logging.DEBUG)

    def handle(request):
        return httpx.Response(401, json={"error": {"message": f"invalid key {TOKEN}"}})

    async def run():
        provider = cloud(handle)
        try:
            with pytest.raises(LLMUnavailable) as failure:
                await provider.complete("s", "u")
            assert TOKEN not in "".join(traceback.format_exception(failure.value))
        finally:
            await provider.aclose()

    asyncio.run(run())
    assert TOKEN not in caplog.text


@pytest.mark.parametrize("active,token,expected", [
    (True, TOKEN, True), (True, "", False), (False, TOKEN, False), (False, "", False),
])
def test_cloud_mode_needs_both_the_toggle_and_a_token(monkeypatch, active, token, expected):
    monkeypatch.setattr(settings, "ai_token_active", active)
    monkeypatch.setattr(settings, "ai_api_token", token)
    factory._provider = None
    factory._provider_key = None

    assert factory.ai_active() is expected
    assert factory.effective_provider() == ("cloud" if expected else settings.llm_provider)
    assert isinstance(factory.get_provider().primary, CloudProvider) is expected


def test_an_unusable_endpoint_degrades_to_offline_instead_of_failing_the_start(monkeypatch):
    monkeypatch.setattr(settings, "ai_token_active", True)
    monkeypatch.setattr(settings, "ai_api_token", TOKEN)
    monkeypatch.setattr(settings, "ai_base_url", "http://service.example/v1")
    factory._provider = None
    factory._provider_key = None

    provider = factory.get_provider()
    assert provider.primary is None
    assert asyncio.run(provider.health()) is False
    assert factory.provider_status()["offline"] is True


def test_health_falls_back_to_the_model_list_and_never_posts_reader_text():
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/key"):
            return httpx.Response(404, json={"error": {"message": "not found"}})
        return httpx.Response(200, json={"data": [{"id": "test-model"}]})

    async def run():
        provider = cloud(handle)
        try:
            assert await provider.health() is True
        finally:
            await provider.aclose()

    asyncio.run(run())
    assert calls == [("GET", "/v1/key"), ("GET", "/v1/models")]


def test_health_trusts_a_key_probe_and_gives_up_when_it_says_401():
    """OpenRouter's /models is public; only /key tells a bad key from a good one."""
    calls = []
    status = {"code": 200}

    def handle(request):
        calls.append(request.url.path)
        return httpx.Response(status["code"], json={"data": {"label": "test"}})

    async def run():
        provider = cloud(handle)
        try:
            assert await provider.health() is True
            status["code"] = 401
            assert await provider.health() is False
            assert provider.unusable
            assert await provider.health() is False
        finally:
            await provider.aclose()

    asyncio.run(run())
    # Two probes hit the network; the third is answered from the sticky flag without a request.
    assert calls == ["/v1/key", "/v1/key"]


def test_an_invalid_key_marks_the_reader_offline_but_a_rejected_request_does_not():
    def make(status):
        calls = []

        def handle(request):
            calls.append(request.url.path)
            if request.url.path.endswith("/key"):
                return httpx.Response(404, json={"error": {"message": "not found"}})
            if request.url.path.endswith("/models"):
                return httpx.Response(200, json={"data": []})
            return httpx.Response(status, json={"error": {"message": "no"}})

        return calls, handle

    async def run(status):
        calls, handle = make(status)
        provider = ResilientProvider(cloud(handle))
        try:
            assert await provider.complete("s", "u") == ""
            return provider.offline, calls
        finally:
            await provider.aclose()

    offline, calls = asyncio.run(run(401))
    assert offline is True and calls.count("/v1/chat/completions") == 1

    online, calls = asyncio.run(run(400))
    # A 400 that names neither the key nor reasoning is final: nothing is narrowed, so no second attempt.
    assert online is False and calls.count("/v1/chat/completions") == 1


def test_a_strict_schema_drops_count_keywords_and_steps_down_when_refused():
    bodies = []

    def handle(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        body = json.loads(request.content)
        bodies.append(body)
        if "response_format" in body and body["response_format"]["type"] == "json_schema":
            return httpx.Response(400, json={"error": {"message": "unsupported"}})
        return answer('{"questions":["a","b"]}')

    async def run():
        provider = cloud(handle)
        try:
            assert await provider.complete("s", "u", json_schema=SCHEMA) == '{"questions":["a","b"]}'
            # The downgrade is remembered, so the refusal is paid once per process.
            await provider.complete("s", "u", json_schema=SCHEMA)
        finally:
            await provider.aclose()

    asyncio.run(run())
    sent = bodies[0]["response_format"]["json_schema"]["schema"]["properties"]["questions"]
    assert "minItems" not in sent and "maxItems" not in sent and sent["type"] == "array"
    assert [body.get("response_format", {}).get("type") for body in bodies] == [
        "json_schema", "json_object", "json_object"]
    # A schema complaint must not cost the reasoning switch: that would refill max_tokens with thinking.
    assert all("reasoning_effort" in body for body in bodies)


def test_a_model_that_demands_reasoning_loses_the_switch_and_keeps_the_schema():
    """OpenRouter answers 400 "Reasoning is mandatory for this endpoint and cannot be disabled"."""
    bodies = []

    def handle(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "reasoning" in body or "reasoning_effort" in body:
            return httpx.Response(400, json={"error": {
                "message": "Reasoning is mandatory for this endpoint and cannot be disabled."}})
        return answer('{"questions":["a","b"]}')

    async def run():
        provider = cloud(handle)
        try:
            assert await provider.complete("s", "u", json_schema=SCHEMA) == '{"questions":["a","b"]}'
            assert provider._reasoning_off is False and provider._schema_level == SCHEMA_STRICT
        finally:
            await provider.aclose()

    asyncio.run(run())
    assert len(bodies) == 2
    assert bodies[1]["response_format"]["type"] == "json_schema"


def test_a_key_refused_with_400_goes_offline_instead_of_degrading_every_later_request():
    """Gemini reports a bad key as 400. Read as a shape complaint it would strip the schema
    for the rest of the process and keep paying for probes on a key that cannot work."""
    calls = []

    def handle(request):
        calls.append(request.url.path)
        return httpx.Response(400, json={"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                                   "message": "Please pass a valid API key"}})

    async def run():
        provider = cloud(handle)
        try:
            with pytest.raises(LLMUnavailable):
                await provider.complete("s", "u", json_schema=SCHEMA)
            assert provider._schema_level == SCHEMA_STRICT and provider._reasoning_off is True
            assert await provider.health() is False
        finally:
            await provider.aclose()

    asyncio.run(run())
    assert calls == ["/v1/chat/completions"]


def test_a_wrong_model_name_goes_offline_instead_of_failing_every_paragraph_quietly():
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404, json={"error": {"message": "No endpoints found for made-up/model"}})

    async def run():
        provider = cloud(handle)
        try:
            with pytest.raises(LLMUnavailable):
                await provider.complete("s", "u")
            assert provider.unusable
            assert await provider.health() is False
        finally:
            await provider.aclose()

    asyncio.run(run())
    # The probe is skipped once the provider gave up: no quota spent on a model that cannot work.
    assert calls == ["/v1/chat/completions"]


def test_reasoning_that_eats_the_whole_budget_marks_the_model_unusable():
    """A mandatory-reasoning model returns finish_reason "length" and no text, billed every time."""

    def handle(request):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 512, "completion_tokens_details": {"reasoning_tokens": 512}}})

    async def run():
        provider = cloud(handle)
        try:
            with pytest.raises(LLMUnavailable):
                await provider.complete("s", "u")
            assert "reasoning" in provider.unusable
            assert await provider.health() is False
        finally:
            await provider.aclose()

    asyncio.run(run())


def test_an_exhausted_ladder_is_a_rejected_request_not_an_outage():
    bodies = []

    def handle(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(400, json={"error": {"message": "unsupported"}})

    async def run():
        provider = cloud(handle)
        try:
            with pytest.raises(LLMRequestRejected):
                await provider.complete("s", "u", json_schema=SCHEMA)
            assert provider.unusable is None
        finally:
            await provider.aclose()

    asyncio.run(run())
    # Strict schema → json_object → no schema. The reasoning switch is not a rung: thinking would refill max_tokens.
    assert len(bodies) == 3
    assert "response_format" not in bodies[2] and bodies[2]["reasoning"] == {"enabled": False}


def test_a_400_without_a_reasoning_complaint_never_switches_thinking_on():
    """deepseek-v4-flash thinks by default and spent 254 of 300 max_tokens on it, answering nothing
    (measured through OpenRouter). An unrelated 400 must not trade the switch away for the whole process."""
    bodies = []

    def handle(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(400, json={"error": {"message": "unsupported"}})

    async def run():
        provider = cloud(handle)
        try:
            with pytest.raises(LLMRequestRejected):
                await provider.complete("s", "u")
            assert provider._reasoning_off is True and provider.unusable is None
        finally:
            await provider.aclose()

    asyncio.run(run())
    assert len(bodies) == 1 and bodies[0]["reasoning"] == {"enabled": False}


def test_openrouter_is_asked_for_its_fastest_endpoint_and_other_services_never_see_the_field():
    bodies = []

    def handle(request):
        bodies.append(json.loads(request.content))
        return answer()

    async def run():
        for base_url, sort in [("https://openrouter.ai/api/v1", "latency"), ("https://service.example/v1", "latency"),
                               ("https://openrouter.ai/api/v1", "")]:
            provider = CloudProvider(base_url, "test-model", TOKEN, transport=httpx.MockTransport(handle), provider_sort=sort)
            try:
                assert await provider.complete("s", "u") == "Китап"
            finally:
                await provider.aclose()

    asyncio.run(run())
    assert [body.get("provider") for body in bodies] == [{"sort": "latency"}, None, None]


def test_a_misspelled_endpoint_sort_is_dropped_with_a_warning_instead_of_reaching_the_service(caplog):
    """An unknown value would make OpenRouter answer 400 to every generation while health() stays green."""
    bodies = []

    def handle(request):
        bodies.append(json.loads(request.content))
        return answer()

    async def run():
        for sort in ["latencly", "Latency", " LATENCY ", "price"]:
            provider = CloudProvider("https://openrouter.ai/api/v1", "test-model", TOKEN,
                                     transport=httpx.MockTransport(handle), provider_sort=sort)
            try:
                assert await provider.complete("s", "u") == "Китап"
            finally:
                await provider.aclose()

    with caplog.at_level(logging.WARNING, logger="kitapbu"):
        asyncio.run(run())
    assert [body.get("provider") for body in bodies] == [
        None, {"sort": "latency"}, {"sort": "latency"}, {"sort": "price"}]
    assert sum("AI_PROVIDER_SORT" in record.message for record in caplog.records) == 1


def test_the_factory_hands_the_configured_endpoint_sort_to_the_cloud_provider(monkeypatch):
    monkeypatch.setattr(settings, "ai_token_active", True)
    monkeypatch.setattr(settings, "ai_api_token", TOKEN)
    monkeypatch.setattr(settings, "ai_base_url", "https://openrouter.ai/api/v1")
    monkeypatch.setattr(settings, "ai_provider_sort", "throughput")
    factory._provider = None
    factory._provider_key = None
    try:
        assert factory.get_provider().primary._provider_sort == "throughput"
    finally:
        asyncio.run(factory.close_provider())


def test_a_configured_cloud_that_is_offline_still_warns_that_text_may_leave(monkeypatch):
    monkeypatch.setattr(settings, "ai_token_active", True)
    monkeypatch.setattr(settings, "ai_api_token", TOKEN)
    monkeypatch.setattr(settings, "ai_base_url", "http://service.example/v1")
    factory._provider = None
    factory._provider_key = None

    status = factory.provider_status()

    assert status["offline"] is True and status["external"] is True
    assert status["provider"] == "mock" and status["configured_provider"] == "cloud"
    assert "настроена" in status["message"] and TOKEN not in json.dumps(status)


def test_an_empty_answer_is_this_request_s_problem_not_an_outage():
    async def run():
        provider = cloud(lambda request: answer("   "))
        try:
            with pytest.raises(LLMRequestRejected):
                await provider.complete("s", "u")
        finally:
            await provider.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("url,token", [
    ("http://service.example/v1", TOKEN), ("https://service.example/v1", ""), ("ftp://service.example", TOKEN),
])
def test_the_cloud_client_refuses_a_plaintext_endpoint_or_a_missing_token(url, token):
    with pytest.raises(ValueError):
        CloudProvider(url, "model", token)


def test_switching_the_toggle_rebuilds_the_provider_without_storing_the_token(monkeypatch):
    first = factory.get_provider()
    monkeypatch.setattr(settings, "ai_token_active", True)
    monkeypatch.setattr(settings, "ai_api_token", TOKEN)
    second = factory.get_provider()

    assert first is not second
    assert isinstance(second.primary, CloudProvider)
    assert TOKEN not in repr(factory._provider_key)


def test_the_toggle_and_the_token_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("AI_TOKEN_ACTIVE", "true")
    monkeypatch.setenv("AI_API_TOKEN", "  env-token  ")
    monkeypatch.setenv("AI_MODEL", "some-model")
    monkeypatch.setenv("SECRET_KEY", "test")

    fresh = Settings()

    assert fresh.ai_token_active is True
    assert fresh.ai_api_token == "env-token"
    assert fresh.ai_model == "some-model"
