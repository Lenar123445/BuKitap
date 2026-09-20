"""Photo -> Yandex wire response -> stored text -> reader and selection tools."""

import io
import re
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import ingest, main, ocr
from app.config import settings
from app.db import get_db


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "ocr-workflow.db")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    monkeypatch.setattr(settings, "embeddings_enabled", False)
    monkeypatch.setattr(settings, "yandex_api_key", "")
    monkeypatch.setattr(settings, "yandex_vision_api_key", "test-vision-key")
    with TestClient(main.app) as instance:
        yield instance


def headers(client):
    token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
    return {"X-CSRF-Token": token}


def image_file():
    content = io.BytesIO()
    Image.new("RGB", (100, 60), "white").save(content, format="PNG")
    return ("photo.png", content.getvalue(), "image/png")


def test_yandex_photo_opens_as_real_text_with_working_selection_tools(client, monkeypatch):
    source = "Әминә китап укый. Кояш балкый."
    recognize = ocr.recognize
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"result": {"textAnnotation": {"fullText": source}}})
    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(ocr, "recognize", lambda image, **kwargs: recognize(image, transport=transport, **kwargs))
    csrf = headers(client)
    response = client.post("/api/documents", headers=csrf, files={"files": image_file()},
                           data={"title": "OCR photo check", "ocr_provider": "yandex"})
    assert response.status_code == 200, response.text
    doc_id = response.json()["doc_id"]
    assert response.json()["page_count"] == 1 and len(requests) == 1
    with get_db() as conn:
        assert conn.execute("SELECT raw_text FROM pages WHERE doc_id=?", (doc_id,)).fetchone()[0] == source
        assert conn.execute("SELECT source_type FROM documents WHERE id=?", (doc_id,)).fetchone()[0] == "image"
    response = client.get(f"/read/{doc_id}")
    assert response.status_code == 200 and "OCR photo check" in response.text
    page = client.get(f"/api/pages/{doc_id}/1").json()
    assert page["analysis"]["text"] == source
    for token in page["analysis"]["tokens"]:
        assert source[token["start"]:token["end"]] == token["surface"]
    start = source.index("китап")
    selection = {"doc_id": doc_id, "page_no": 1,
                 "selection": {"start": start, "end": start + 5, "text": "китап"},
                 "sentence": source, "paragraph": source}
    translated = client.post("/api/selection", headers=csrf, json={**selection, "action": "translate"})
    assert translated.status_code == 200 and translated.json()["word"]["translation"]
    parsed = client.post("/api/selection", headers=csrf, json={**selection, "action": "morph"})
    assert parsed.status_code == 200 and parsed.json()["tokens"][0]["lemma"] == "китап"
    adapted = client.post("/api/selection", headers=csrf, json={**selection, "action": "simplify"})
    assert adapted.status_code == 200 and adapted.json()["original"] == "китап"
    # OCR success does not imply a connected LLM: offline adaptation must fall back safely.
    assert "reason_code" in adapted.json()


def test_ocr_service_error_does_not_save_a_partial_document(client, monkeypatch):
    def failed(image, **kwargs):
        raise ocr.OCRError("access_denied", "Яндекс OCR отклонил доступ.", status_code=403)
    monkeypatch.setattr(ocr, "recognize", failed)
    response = client.post("/api/documents", headers=headers(client), files={"files": image_file()},
                           data={"title": "Must not be saved", "ocr_provider": "yandex"})
    assert response.status_code == 422 and "отклонил доступ" in response.json()["detail"]
    with get_db() as conn:
        assert conn.execute("SELECT count(*) FROM documents WHERE is_demo=0").fetchone()[0] == 0


def test_upload_timeout_returns_before_client_timeout_and_never_saves_late(client, monkeypatch):
    finished = threading.Event()
    def slow(*args, **kwargs):
        time.sleep(0.1)
        finished.set()
        return ["Әминә китап укый."]
    monkeypatch.setattr(ingest, "extract_pages", slow)
    monkeypatch.setattr(main, "UPLOAD_PROCESSING_TIMEOUT", 0.01)
    response = client.post("/api/documents", headers=headers(client),
                           files={"files": image_file()}, data={"ocr_provider": "yandex"})
    assert response.status_code == 504, response.text
    assert finished.wait(2)
    with get_db() as conn:
        assert conn.execute("SELECT count(*) FROM documents WHERE is_demo=0").fetchone()[0] == 0
