"""Yandex Vision OCR for printed Tatar, with bounded payloads and safe errors."""
import base64
import io
import json

import httpx
from PIL import ImageOps

from app.config import settings

ENDPOINT = "https://ocr.api.cloud.yandex.net/ocr/v1/recognizeText"
MAX_PIXELS = 20_000_000
MAX_BYTES = 10 * 1024 * 1024


def _api_key():
    return (settings.yandex_vision_api_key or settings.yandex_api_key).strip()


def configured():
    return bool(_api_key() and settings.yandex_folder_id.strip())


def recognize(image, *, transport=None):
    if not configured():
        raise ValueError("Яндекс OCR не настроен: на сервере нужны YANDEX_VISION_API_KEY (или YANDEX_API_KEY) и YANDEX_FOLDER_ID.")
    if image.width * image.height > MAX_PIXELS:
        raise ValueError("Яндекс OCR принимает изображения до 20 мегапикселей. Уменьшите изображение.")
    normalized = ImageOps.exif_transpose(image).convert("RGB")
    buffer = io.BytesIO()
    normalized.save(buffer, format="PNG")
    content, mime_type = buffer.getvalue(), "image/png"
    if len(content) > MAX_BYTES:
        buffer = io.BytesIO()
        normalized.save(buffer, format="JPEG", quality=90)
        content, mime_type = buffer.getvalue(), "image/jpeg"
    if len(content) > MAX_BYTES:
        raise ValueError("Файл для Яндекс OCR превышает 10 МБ. Уменьшите изображение.")
    headers = {"Authorization": f"Api-Key {_api_key()}",
               "x-folder-id": settings.yandex_folder_id, "x-data-logging-enabled": "false"}
    body = {"mimeType": mime_type, "languageCodes": ["tt", "ru"], "model": "page",
            "content": base64.b64encode(content).decode("ascii")}
    try:
        with httpx.Client(timeout=httpx.Timeout(settings.yandex_ocr_timeout, connect=5),
                          follow_redirects=False, transport=transport) as client:
            response = client.post(ENDPOINT, json=body, headers=headers)
        if response.status_code in (401, 403):
            raise ValueError("Яндекс OCR отклонил доступ. Проверьте ключ, каталог и роль ai.vision.user у сервисного аккаунта.")
        if response.status_code == 429:
            raise ValueError("Лимит Яндекс OCR исчерпан. Попробуйте позже или выберите распознавание на компьютере.")
        response.raise_for_status()
        # REST streaming gateways may wrap a result and return one JSON object per line.
        try:
            payloads = [response.json()]
        except ValueError:
            payloads = [json.loads(line) for line in response.text.splitlines() if line.strip()]
        texts = []
        for payload in payloads:
            result = payload.get("result", payload)
            annotation = result.get("textAnnotation", {})
            text = annotation.get("fullText")
            if not isinstance(text, str):
                text = "\n\n".join("\n".join(str(line.get("text", "")) for line in block.get("lines", []))
                                     for block in annotation.get("blocks", []))
            if text.strip():
                texts.append(text.strip())
        if not texts:
            raise ValueError("Яндекс OCR не обнаружил текст. Попробуйте более чёткое фото страницы.")
        return "\n\n".join(texts)
    except httpx.TimeoutException:
        raise ValueError("Яндекс OCR не ответил вовремя. Повторите загрузку или выберите распознавание на компьютере.") from None
    except (httpx.HTTPError, json.JSONDecodeError, TypeError, AttributeError):
        # Never expose vendor response bodies, request headers, or credentials.
        raise ValueError("Не удалось распознать страницу через Яндекс OCR. Проверьте подключение и настройки сервиса.") from None
