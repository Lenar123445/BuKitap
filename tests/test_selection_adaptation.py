"""Selection HTTP transport: Unicode spans, trusted context and visible failure reasons."""

import json
import re

from fastapi.testclient import TestClient
import pytest

from app import adapt
from app.config import settings
from app.db import get_db
from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "selection.db")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    monkeypatch.setattr(settings, "embeddings_enabled", False)
    with TestClient(app) as instance:
        yield instance


@pytest.mark.parametrize("selection,replacement", [
    ("гаять", "бик"),
    ("гаять зур китап", "бик зур китап"),
])
def test_validated_word_and_text_reach_reader_with_server_derived_context(client, monkeypatch, selection, replacement):
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
    headers = {"X-CSRF-Token": csrf}
    source = "😀 Бу гаять зур китап. Бу китап безгә кирәк."
    uploaded = client.post("/api/documents", headers=headers, data={"title": "Selection test", "text": source})
    assert uploaded.status_code == 200
    doc_id = uploaded.json()["doc_id"]
    calls = []

    async def rewrite(text, state, comment="", context="", *, selection=False, context_start=None):
        calls.append((text, comment, context, selection, context_start))
        return {"original": text, "text": replacement, "validated": True, "mode": "auto",
                "reason_code": "adapted", "message": "Сложность снижена.", "fail_stage": None,
                "glosses": [], "morph_hints": [], "knobs": {}}

    monkeypatch.setattr(adapt, "adapt_text", rewrite)
    start = source.index(selection)
    response = client.post("/api/selection", headers=headers, json={
        "doc_id": doc_id, "page_no": 1, "action": "simplify",
        "selection": {"start": start, "end": start + len(selection), "text": selection},
        "sentence": "Untrusted client sentence", "paragraph": "Untrusted client context",
    })
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["validated"] and result["text"] == replacement and result["original"] == selection
    assert calls == [(selection, "", source, True, start)]
    with get_db() as conn:
        assert conn.execute("SELECT raw_text FROM pages WHERE doc_id=?", (doc_id,)).fetchone()[0] == source
        saved = conn.execute("SELECT validated,result FROM adaptations WHERE doc_id=? AND scope='selection'", (doc_id,)).fetchone()
    assert saved["validated"] == 1 and json.loads(saved["result"])["text"] == replacement


def test_selection_returns_the_specific_model_failure_without_an_http_error(client, monkeypatch):
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
    source = "Китапханәдә"
    with get_db() as conn:
        paragraph = conn.execute("SELECT raw_text FROM pages WHERE doc_id=1 AND page_no=1").fetchone()[0]
    start = paragraph.index(source)

    async def busy(text, state, **kwargs):
        return {"original": text, "text": text, "validated": False, "fail_stage": None,
                "reason_code": "busy", "message": "Модель сейчас занята. Повторите чуть позже.",
                "glosses": [], "morph_hints": [], "knobs": {}}

    monkeypatch.setattr(adapt, "adapt_text", busy)
    response = client.post("/api/selection", headers={"X-CSRF-Token": csrf}, json={
        "doc_id": 1, "page_no": 1, "action": "simplify",
        "selection": {"start": start, "end": start + len(source), "text": source},
        "sentence": source, "paragraph": source,
    })
    assert response.status_code == 200
    assert response.json()["text"] == source and not response.json()["validated"]
    assert response.json()["reason_code"] == "busy"
    assert response.json()["message"] == "Модель сейчас занята. Повторите чуть позже."
