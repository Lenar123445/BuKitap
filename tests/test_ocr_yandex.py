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
    monkeypatch.setattr(ocr.time, "sleep", lambda seconds: None)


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
    assert "x-folder-id" not in request.headers
    assert request.headers["x-data-logging-enabled"] == "false"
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


def test_api_key_uses_its_service_account_folder_without_folder_setting(vision, monkeypatch):
    monkeypatch.setattr(settings, "yandex_folder_id", "")
    assert ocr.configured()
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"textAnnotation": {"fullText": "Китап"}}))
    assert ocr.recognize(picture(), transport=transport) == "Китап"


def test_empty_page_can_be_preserved_inside_a_document(vision):
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"result": {"textAnnotation": {"fullText": ""}}}))
    assert ocr.recognize(picture(), allow_empty=True, transport=transport) == ""


@pytest.mark.parametrize("payload", [[], {"result": None}, {"result": {}},
                                   {"textAnnotation": {"fullText": ["not text"]}}])
def test_malformed_success_is_not_mistaken_for_an_empty_page(vision, payload):
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json=payload))
    with pytest.raises(ocr.OCRError) as error:
        ocr.recognize(picture(), allow_empty=True, transport=transport)
    assert error.value.code == "invalid_response"


def test_ndjson_results_and_stream_errors(vision):
    part = json.dumps({"result": {"textAnnotation": {"fullText": "Китап"}}})
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text=part + "\n" + part))
    assert ocr.recognize(picture(), transport=transport) == "Китап\n\nКитап"
    error = json.dumps({"error": {"message": "vision-secret"}})
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text=part + "\n" + error))
    with pytest.raises(ocr.OCRError) as failure:
        ocr.recognize(picture(), transport=transport)
    assert failure.value.code == "service_error" and "vision-secret" not in str(failure.value)


@pytest.mark.parametrize("failure,code", [(httpx.ConnectTimeout, "connect_timeout"),
                                        (httpx.ReadTimeout, "response_timeout"),
                                        (httpx.ConnectError, "network_error")])
def test_network_stage_is_reported_without_raw_details(vision, failure, code, caplog):
    def handle(request):
        raise failure("vision-secret", request=request)
    with pytest.raises(ocr.OCRError) as error:
        ocr.recognize(picture(), transport=httpx.MockTransport(handle))
    assert error.value.code == code
    assert "vision-secret" not in str(error.value) + caplog.text


def test_transient_failure_retries_once_but_access_denial_does_not(vision):
    statuses = iter([429, 200])
    seen = []
    def handle(request):
        seen.append(request)
        return httpx.Response(next(statuses), json={"textAnnotation": {"fullText": "Китап"}})
    assert ocr.recognize(picture(), transport=httpx.MockTransport(handle)) == "Китап"
    assert len(seen) == 2
    seen.clear()
    def denied(request):
        seen.append(request)
        return httpx.Response(403, headers={"x-request-id": "req-123"})
    with pytest.raises(ocr.OCRError) as error:
        ocr.recognize(picture(), transport=httpx.MockTransport(denied))
    assert len(seen) == 1 and error.value.status_code == 403 and error.value.request_id == "req-123"


def test_remaining_budget_limits_network_wait_and_forbids_late_retry(vision):
    seen = []
    def handle(request):
        seen.append(request)
        return httpx.Response(503, headers={"retry-after": "10"})
    with pytest.raises(ocr.OCRError):
        ocr.recognize(picture(), timeout=0.5, transport=httpx.MockTransport(handle))
    assert len(seen) == 1
    assert 0 < seen[0].extensions["timeout"]["read"] <= 0.5
    with pytest.raises(ocr.OCRError) as failure:
        ocr.recognize(picture(), timeout=0, transport=httpx.MockTransport(handle))
    assert failure.value.code == "response_timeout" and len(seen) == 1
