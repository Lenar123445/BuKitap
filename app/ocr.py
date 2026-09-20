"""Yandex Vision OCR with bounded retries and diagnostics that never include text or keys."""
import base64
import io
import json
import logging
import re
import time

import httpx
from PIL import ImageOps

from app.config import settings

ENDPOINT = "https://ocr.api.cloud.yandex.net/ocr/v1/recognizeText"
MAX_PIXELS = 20_000_000
MAX_BYTES = 10 * 1024 * 1024
logger = logging.getLogger("kitapbu.ocr")


class OCRError(ValueError):
    def __init__(self, code, message, *, status_code=None, request_id=None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.request_id = request_id


def _api_key():
    return settings.yandex_vision_api_key.strip() or settings.yandex_api_key.strip()


def configured():
    # API keys already identify the service account's folder. x-folder-id is for IAM auth.
    return bool(_api_key())


def _http_error(status, request_id=None):
    if status in (401, 403):
        code, message = "access_denied", (
            "Яндекс OCR отклонил доступ. Проверьте срок действия ключа, роль ai.vision.user "
            "и область доступа ключа yc.ai.vision.execute.")
    elif status == 429:
        code, message = "rate_limited", "Лимит Яндекс OCR исчерпан. Попробуйте позже или загрузите меньше страниц."
    elif status in (400, 413, 422):
        code, message = "invalid_request", "Яндекс OCR отклонил изображение. Проверьте формат и размер страницы."
    else:
        code, message = "service_unavailable", "Не удалось распознать страницу: сервис Яндекс OCR временно недоступен. Повторите позже."
    return OCRError(code, message, status_code=status, request_id=request_id)


def _text(response, allow_empty):
    try:
        payloads = [response.json()]
    except ValueError:
        payloads = [json.loads(line) for line in response.text.splitlines() if line.strip()]
    if not payloads:
        raise OCRError("invalid_response", "Яндекс OCR вернул пустой ответ. Повторите загрузку.")
    texts = []
    for payload in payloads:
        if not isinstance(payload, dict):
            raise TypeError("OCR payload must be an object")
        if "error" in payload:
            # A streaming gateway may deliver an error after HTTP 200, even after a result.
            raise OCRError("service_error", "Яндекс OCR сообщил об ошибке обработки. Повторите загрузку позже.")
        result = payload.get("result", payload)
        annotation = result["textAnnotation"]
        if not isinstance(annotation, dict):
            raise TypeError("OCR annotation must be an object")
        text = annotation.get("fullText")
        if text is None:
            text = "\n\n".join("\n".join(line.get("text", "") for line in block.get("lines", []))
                                 for block in annotation.get("blocks", []))
        if not isinstance(text, str):
            raise TypeError("OCR text must be a string")
        if text.strip():
            texts.append(text.strip())
    if not texts and not allow_empty:
        raise OCRError("no_text", "Яндекс OCR не обнаружил текст. Попробуйте более чёткое фото страницы.")
    return "\n\n".join(texts)


def recognize(image, *, transport=None, timeout=None, allow_empty=False):
    if not configured():
        raise OCRError("not_configured", "Яндекс OCR не настроен: на сервере нужен YANDEX_VISION_API_KEY (или YANDEX_API_KEY).")
    if image.width * image.height > MAX_PIXELS:
        raise OCRError("image_too_large", "Яндекс OCR принимает изображения до 20 мегапикселей. Уменьшите изображение.")
    started = time.monotonic()
    budget = min(settings.yandex_ocr_timeout, timeout) if timeout is not None else settings.yandex_ocr_timeout
    deadline = started + max(0, budget)
    normalized = ImageOps.exif_transpose(image).convert("RGB")
    buffer = io.BytesIO()
    normalized.save(buffer, format="PNG")
    content, mime_type = buffer.getvalue(), "image/png"
    if len(content) > MAX_BYTES:
        buffer = io.BytesIO()
        normalized.save(buffer, format="JPEG", quality=90)
        content, mime_type = buffer.getvalue(), "image/jpeg"
    if len(content) > MAX_BYTES:
        raise OCRError("image_too_large", "Файл для Яндекс OCR превышает 10 МБ. Уменьшите изображение.")
    headers = {"Authorization": f"Api-Key {_api_key()}", "x-data-logging-enabled": "false"}
    body = {"mimeType": mime_type, "languageCodes": ["tt", "ru"], "model": "page",
            "content": base64.b64encode(content).decode("ascii")}
    status, request_id = None, None
    try:
        with httpx.Client(follow_redirects=False, transport=transport) as client:
            for attempt in range(2):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise httpx.ReadTimeout("OCR budget exhausted")
                response = client.post(ENDPOINT, json=body, headers=headers,
                                       timeout=httpx.Timeout(remaining, connect=min(5, remaining)))
                status = response.status_code
                candidate_id = response.headers.get("x-request-id", "")
                request_id = candidate_id if re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", candidate_id) else None
                if status in (429, 502, 503, 504) and attempt == 0:
                    retry_after = response.headers.get("retry-after", "1")
                    delay = float(retry_after) if re.fullmatch(r"\d+(?:\.\d+)?", retry_after) else 1
                    delay = max(1, delay)
                    if delay <= 2 and deadline - time.monotonic() > delay + 1:
                        logger.info("yandex_ocr retry status=%s request_id=%s", status, request_id)
                        time.sleep(delay)
                        continue
                if not 200 <= status < 300:
                    raise _http_error(status, request_id)
                result = _text(response, allow_empty)
                if time.monotonic() > deadline:
                    raise httpx.ReadTimeout("OCR budget exhausted")
                logger.info("yandex_ocr success elapsed=%.2f chars=%s request_id=%s",
                            time.monotonic() - started, len(result), request_id)
                return result
    except OCRError as exc:
        logger.warning("yandex_ocr failure code=%s status=%s elapsed=%.2f request_id=%s",
                       exc.code, status, time.monotonic() - started, request_id)
        raise
    except httpx.TimeoutException as exc:
        code = "connect_timeout" if isinstance(exc, httpx.ConnectTimeout) else "response_timeout"
        logger.warning("yandex_ocr failure code=%s elapsed=%.2f", code, time.monotonic() - started)
        message = ("Не удалось подключиться к Яндекс OCR за отведённое время. Проверьте сеть сервера, DNS и доступ к HTTPS."
                   if code == "connect_timeout" else
                   "Яндекс OCR не ответил вовремя. Попробуйте фото одной страницы или повторите позже.")
        raise OCRError(code, message, status_code=status, request_id=request_id) from None
    except httpx.HTTPError:
        logger.warning("yandex_ocr failure code=network_error elapsed=%.2f", time.monotonic() - started)
        raise OCRError("network_error", "Нет соединения с Яндекс OCR. Проверьте DNS, HTTPS-доступ и прокси на сервере.") from None
    except (ValueError, KeyError, TypeError, AttributeError):
        logger.warning("yandex_ocr failure code=invalid_response status=%s elapsed=%.2f request_id=%s",
                       status, time.monotonic() - started, request_id)
        raise OCRError("invalid_response", "Яндекс OCR вернул некорректный ответ. Повторите загрузку позже.",
                       status_code=status, request_id=request_id) from None
