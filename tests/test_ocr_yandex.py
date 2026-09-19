"""Yandex Vision OCR: wire format, bounded payloads and safe errors, all offline."""
import json

import httpx
import pytest
from PIL import Image

from app import ocr
from app.config import settings


@pytest.fixture
def vision(monkeypatch):
    monkeypatch.setattr(settings, "yandex_vision_api_key", "vision-secret")
    monkeypatch.setattr(settings, "yandex_api_key", "")
    monkeypatch.setattr(settings, "yandex_folder_id", "folder-1")


def picture(width=100, height=60):
    return Image.new("RGB", (width, height), "white")


def test_vision_key_is_preferred_and_only_travels_in_a_header(vision):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={"result": {"textAnnotation": {"fullText": "Китап матур.\n"}}})

    assert ocr.recognize(picture(), transport=httpx.MockTransport(handle)) == "Китап матур."
    request = seen[0]
    body = json.loads(request.content)
    assert request.headers["authorization"] == "Api-Key vision-secret"
    assert request.headers["x-folder-id"] == "folder-1" and request.headers["x-data-logging-enabled"] == "false"
    assert body["languageCodes"] == ["tt", "ru"] and body["mimeType"] == "image/png" and body["model"] == "page"
    assert "vision-secret" not in str(request.url)


def test_the_translate_key_is_the_fallback_without_a_vision_key(vision, monkeypatch):
    monkeypatch.setattr(settings, "yandex_vision_api_key", "")
    monkeypatch.setattr(settings, "yandex_api_key", "translate-secret")
    seen = []
    payload = {"result": {"textAnnotation": {"blocks": [{"lines": [{"text": "Бер"}, {"text": "ике"}]}, {"lines": [{"text": "өч"}]}]}}}

    text = ocr.recognize(picture(), transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json=payload)))

    assert seen[0].headers["authorization"] == "Api-Key translate-secret"
    # Without fullText the blocks are joined line by line, paragraph by paragraph.
    assert text == "Бер\nике\n\nөч"


@pytest.mark.parametrize("status,fragment", [(401, "отклонил"), (403, "отклонил"), (429, "Лимит"), (500, "Не удалось")])
def test_vendor_errors_become_short_messages_that_never_quote_the_body(vision, status, fragment):
    transport = httpx.MockTransport(lambda r: httpx.Response(status, json={"message": "vendor detail vision-secret"}))
    with pytest.raises(ValueError, match=fragment) as failure:
        ocr.recognize(picture(), transport=transport)
    assert "vision-secret" not in str(failure.value) and "vendor detail" not in str(failure.value)


def test_missing_configuration_and_oversized_images_fail_before_any_request(monkeypatch):
    never = httpx.MockTransport(lambda r: pytest.fail("a request went out"))
    for name in ("yandex_vision_api_key", "yandex_api_key", "yandex_folder_id"):
        monkeypatch.setattr(settings, name, "")
    with pytest.raises(ValueError, match="не настроен"):
        ocr.recognize(picture(), transport=never)
    monkeypatch.setattr(settings, "yandex_vision_api_key", "k")
    monkeypatch.setattr(settings, "yandex_folder_id", "f")
    monkeypatch.setattr(ocr, "MAX_PIXELS", 1000)
    with pytest.raises(ValueError, match="мегапикселей"):
        ocr.recognize(picture(100, 60), transport=never)


def test_blank_recognition_is_reported_as_no_text(vision):
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"result": {"textAnnotation": {"fullText": "  \n"}}}))
    with pytest.raises(ValueError, match="не обнаружил"):
        ocr.recognize(picture(), transport=transport)
