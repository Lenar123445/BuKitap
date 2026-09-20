"""Demo coverage, sentence structure, isolation, delay and HTTP integration."""

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app import adapt, demo_adaptation as demo
from app.analyze import SENTENCE_RE
from app.config import settings
from app.db import get_db
from app.demo_adaptation import thinking_delay as real_thinking_delay
from app.main import app


@pytest.mark.asyncio
async def test_every_demo_word_and_sentence_has_three_levels():
    _, pages = demo.fixtures()
    for page in pages:
        for match in demo.WORD_RE.finditer(page):
            result = await demo.adapt_demo(page, match.group(), {"level": 3},
                                           is_demo=True, selection_start=match.start())
            assert result is not None, match.group()
            assert result["variant_kind"] == "word"
            assert len(result["variants"]) == 3
            assert all(v["text"] for v in result["variants"])
        for match in SENTENCE_RE.finditer(page):
            result = await demo.adapt_demo(page, match.group().strip(), {"level": 3}, is_demo=True)
            assert result is not None, match.group()
            assert result["variant_kind"] == "sentence"
            assert len({v["text"] for v in result["variants"]}) == 3
        result = await demo.adapt_demo(page, page, {"level": 1}, is_demo=True)
        assert result["selected_variant"] == 2
        assert result["text"].count("\n\n") == page.count("\n\n")


@pytest.mark.asyncio
async def test_sentence_splits_and_contextual_names_and_numbers_survive():
    _, pages = demo.fixtures()
    source = "Төш җиткәч, китапханәгә Булат килде."
    result = await demo.adapt_demo(pages[1], source, {"level": 2}, is_demo=True)
    assert result["text"] == "Көн уртасы җитте. Булат китапханәгә килде."
    for page, person in ((pages[0], "Әминә"), (pages[1], "Булат"), (pages[2], "Әминә")):
        result = await demo.adapt_demo(page, "Ул", {}, is_demo=True, selection_start=page.index("Ул"))
        assert result["variants"][2]["text"] == person
    source = "Булатның кулында ике китап бар иде."
    result = await demo.adapt_demo(pages[1], source, {}, is_demo=True)
    assert all("ике" in v["text"] and "Булат" in v["text"] for v in result["variants"])


@pytest.mark.asyncio
async def test_uploaded_modified_and_partial_words_do_not_use_mocks():
    _, pages = demo.fixtures()
    for page, is_demo, source, start in (
        (pages[0], False, "Иртән", 0),
        (pages[0] + " Яңа җөмлә.", True, "Иртән", 0),
        (pages[0], True, "китап", pages[0].index("китапханәгә")),
        (pages[0], True, "турында китап", pages[0].index("турында китап")),
    ):
        assert await demo.adapt_demo(page, source, {}, is_demo=is_demo, selection_start=start) is None
    demo.thinking_delay.assert_not_awaited()


@pytest.mark.asyncio
async def test_thinking_delay_is_async_and_between_five_and_ten_seconds(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(demo, "asyncio", SimpleNamespace(sleep=sleep))
    await real_thinking_delay()
    sleep.assert_awaited_once_with(demo.DEMO_THINK_SECONDS)
    assert 5 <= demo.DEMO_THINK_SECONDS <= 10


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "demo.db")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    monkeypatch.setattr(settings, "embeddings_enabled", False)
    with TestClient(app) as instance:
        yield instance


def test_selection_and_page_work_without_model_and_save_selection(client, monkeypatch):
    live = AsyncMock(side_effect=AssertionError("Demo must not request live generation"))
    monkeypatch.setattr(adapt, "adapt_text", live)
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/read/1").text).group(1)
    _, pages = demo.fixtures()
    source = "Кыз укый башлады һәм вакытны онытты."
    start = pages[0].index(source)
    headers = {"X-CSRF-Token": csrf}
    response = client.post("/api/selection", headers=headers, json={
        "doc_id": 1, "page_no": 1, "action": "simplify",
        "selection": {"start": start, "end": start + len(source), "text": source},
        "sentence": source, "paragraph": pages[0],
    })
    assert response.status_code == 200
    result = response.json()
    assert result["engine"] == "demo_fixture" and len(result["variants"]) == 3
    assert "Әминә" in result["text"] and result["validated"]
    demo.thinking_delay.assert_awaited_once()
    response = client.post("/api/pages/1/1/adapt", headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["engine"] == "demo_fixture" and len(result["variants"]) == 3
    assert demo.thinking_delay.await_count == 2  # One delay per page, not per sentence.
    response = client.post("/api/pages/1/1/adapt/stream", headers=headers)
    assert response.status_code == 200
    events = [json.loads(line) for line in response.text.splitlines()]
    assert events[-1]["type"] == "result"
    assert events[-1]["result"]["variants"] == result["variants"]
    assert demo.thinking_delay.await_count == 3
    with get_db() as conn:
        saved = json.loads(conn.execute("SELECT result FROM adaptations WHERE scope='selection'").fetchone()[0])
        assert saved["variants"] and saved["engine"] == "demo_fixture"
        assert conn.execute("SELECT raw_text FROM pages WHERE doc_id=1 AND page_no=1").fetchone()[0] == pages[0]
    live.assert_not_awaited()


def test_demo_comment_still_uses_real_adaptation(client, monkeypatch):
    live = AsyncMock(return_value={"text": "Иртән", "validated": False})
    monkeypatch.setattr(adapt, "adapt_text", live)
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
    response = client.post("/api/selection", headers={"X-CSRF-Token": csrf}, json={
        "doc_id": 1, "page_no": 1, "action": "comment", "comment": "Объясни форму",
        "selection": {"start": 0, "end": 5, "text": "Иртән"},
        "sentence": "Иртән", "paragraph": "Иртән",
    })
    assert response.status_code == 200
    live.assert_awaited_once()
    demo.thinking_delay.assert_not_awaited()
