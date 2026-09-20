#!/usr/bin/env python3
"""Diagnose OCR without exposing credentials or touching the application database.

The default run is offline. ``--live`` recognizes one image with Yandex OCR;
``--image PATH`` selects a real photo instead of the synthetic Tatar sample.
The OCR client may retry a transient HTTP error once within its timeout budget.
All later checks use a temporary database and local Apertium, never cloud AI,
Translate or Tugan Tel. HTTP upload and browser behavior belong to the test suite.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from difflib import SequenceMatcher
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SAMPLE = (
    "Күңелле көн. Әни өйдә тәмле чәй эчә.\n"
    "Мин яңа китап укыйм. Җылы җил исә.\n"
    "Безнең гаилә зур һәм тату."
)


class Report:
    def __init__(self, live: bool):
        self.live = live
        self.checks: list[dict] = []

    def add(self, stage: str, status: str, message: str, **details) -> None:
        self.checks.append({"stage": stage, "status": status, "message": message, **details})

    @property
    def ok(self) -> bool:
        return not any(check["status"] == "error" for check in self.checks)

    def output(self, as_json: bool) -> None:
        payload = {"ok": self.ok, "live": self.live, "temporary_database": True,
                   "external_text_services_tested": False, "checks": self.checks}
        if as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        print("Проверка OCR: " + ("одна страница, до двух HTTP-попыток к Яндексу" if self.live else "без сетевых запросов"))
        for check in self.checks:
            details = {key: value for key, value in check.items()
                       if key not in {"stage", "status", "message"}}
            suffix = " · " + json.dumps(details, ensure_ascii=False) if details else ""
            print(f"[{check['status']}] {check['stage']}: {check['message']}{suffix}")
        print("Рабочая БД не используется. Перевод и адаптация внешними сервисами не проверялись.")
        if not self.live:
            print("Доступ и качество Yandex OCR ещё не проверены: повторите с --live.")


@contextmanager
def isolated_settings(directory: Path):
    # Set these before importing config: its secret-key fallback otherwise writes
    # .session-secret next to the production database even without init_db().
    overrides = {"DB_PATH": str(directory / "check.db"),
                 "SECRET_KEY": "temporary-ocr-diagnostic-session-key"}
    original_env = {key: os.environ.get(key) for key in overrides}
    os.environ.update(overrides)
    settings = None
    originals = {}
    try:
        from app.config import settings

        changes = {"db_path": directory / "check.db", "morph_provider": "apertium",
                   "ai_token_active": False, "llm_provider": "mock"}
        originals = {key: getattr(settings, key) for key in changes}
        for key, value in changes.items():
            setattr(settings, key, value)
        yield settings
    finally:
        if settings is not None:
            for key, value in originals.items():
                setattr(settings, key, value)
        for key, value in original_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def synthetic_image():
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.truetype("DejaVuSans.ttf", 42)
    measurement = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    bounds = measurement.multiline_textbbox((0, 0), SAMPLE, font=font, spacing=22)
    image = Image.new("RGB", (bounds[2] - bounds[0] + 96, bounds[3] - bounds[1] + 96), "white")
    ImageDraw.Draw(image).multiline_text((48, 48 - bounds[1]), SAMPLE,
                                         font=font, fill="black", spacing=22)
    return image


def ocr_failure(exc: Exception) -> tuple[str, dict]:
    from app.ocr import OCRError

    messages = {
        "not_configured": "Нужен YANDEX_VISION_API_KEY (или YANDEX_API_KEY). YANDEX_FOLDER_ID для OCR не требуется.",
        "access_denied": "Проверьте срок действия ключа, роль ai.vision.user и область доступа yc.ai.vision.execute.",
        "rate_limited": "Проверьте квоты и биллинг Yandex Cloud; повторите позже.",
        "connect_timeout": "Таймаут подключения: проверьте DNS, исходящий HTTPS и прокси сервера.",
        "response_timeout": "Таймаут ожидания ответа: проверьте YANDEX_OCR_TIMEOUT и размер фото; повторите позже.",
        "network_error": "Ошибка соединения: проверьте DNS, исходящий HTTPS и прокси сервера.",
        "image_too_large": "Уменьшите фото: не более 20 мегапикселей и 10 МБ для Yandex OCR.",
        "no_text": "Текст не обнаружен; проверьте резкость и освещение фото.",
        "invalid_request": "Сервис отклонил изображение: проверьте формат и размер фото.",
        "invalid_response": "Сервис вернул некорректный ответ. Повторите проверку позже.",
        "service_error": "Сервис сообщил об ошибке обработки. Повторите проверку позже.",
        "service_unavailable": "Сервис временно недоступен. Повторите проверку позже.",
    }
    # Never print exception messages, vendor bodies or request objects. Only
    # known error codes, numeric HTTP status and a sanitized request ID are safe.
    details = {}
    if isinstance(exc, OCRError):
        if exc.code in messages:
            details["code"] = exc.code
        if isinstance(exc.status_code, int) and 100 <= exc.status_code <= 599:
            details["status_code"] = exc.status_code
        if isinstance(exc.request_id, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", exc.request_id):
            details["request_id"] = exc.request_id
    message = messages.get(details.get("code"), "Запрос не выполнен: проверьте сеть, настройки Yandex OCR и доступность API.")
    return message, details


def recognize_once(args, report: Report, settings) -> str | None:
    from app import ocr
    from PIL import Image

    started = time.perf_counter()
    try:
        if args.image:
            if args.image.stat().st_size > settings.max_upload_mb * 1024 * 1024:
                report.add("image", "error", "Фото превышает MAX_UPLOAD_MB.")
                return None
            with Image.open(args.image) as source:
                if getattr(source, "n_frames", 1) != 1:
                    report.add("image", "error", "Выберите фото с одной страницей для одного OCR-запроса.")
                    return None
                if source.width * source.height > ocr.MAX_PIXELS:
                    report.add("image", "error", "Уменьшите разрешение фото перед отправкой в OCR.")
                    return None
                image = source.copy()
        else:
            image = synthetic_image()
    except (OSError, ValueError, Image.DecompressionBombError):
        report.add("image", "error", "Не удалось открыть фото или локальный шрифт DejaVuSans.ttf.")
        return None
    try:
        with image:
            text = ocr.recognize(image)
    except Exception as exc:
        message, details = ocr_failure(exc)
        report.add("yandex_request", "error", message,
                   seconds=round(time.perf_counter() - started, 3), **details)
        return None
    report.add("yandex_request", "ok", "Текст получен от Yandex OCR.",
               seconds=round(time.perf_counter() - started, 3), characters=len(text))
    if not args.image:
        normalize = lambda value: " ".join(value.casefold().split())
        similarity = SequenceMatcher(None, normalize(SAMPLE), normalize(text), autojunk=False).ratio()
        report.add("recognition_quality", "ok" if similarity >= 0.9 else "error",
                   "Сходство с известным татарским текстом; порог 90%.",
                   similarity=round(similarity, 4))
    else:
        report.add("recognition_quality", "skip", "Для фото нет эталона: качество нужно проверить вручную.")
    return text


def check_text_pipeline(text: str, report: Report) -> None:
    from app import analyze, db
    from app.ingest import extract_pages

    started = time.perf_counter()
    try:
        pages = extract_pages("ocr-result.txt", text.encode("utf-8"))
        report.add("text_extraction", "ok", "Результат OCR принят и разбит на страницы.",
                   pages=len(pages), seconds=round(time.perf_counter() - started, 3))
    except Exception:
        report.add("text_extraction", "error", "Результат не прошёл проверку текста и ограничений загрузки.")
        return
    started = time.perf_counter()
    try:
        db.init_db()
        with db.get_db() as conn:
            user_id = conn.execute("INSERT INTO users(login,pw_hash) VALUES('ocr-check','unused')").lastrowid
            doc_id = conn.execute(
                "INSERT INTO documents(owner_id,title,source_type,page_count) VALUES(?,?,?,?)",
                (user_id, "OCR diagnostic", "image", len(pages)),
            ).lastrowid
            conn.executemany("INSERT INTO pages(doc_id,page_no,raw_text) VALUES(?,?,?)",
                             [(doc_id, number, page) for number, page in enumerate(pages, 1)])
            conn.execute("INSERT INTO reading_sessions(user_id,doc_id) VALUES(?,?)", (user_id, doc_id))
        with db.get_db() as conn:
            stored = conn.execute("SELECT page_no,raw_text FROM pages WHERE doc_id=? ORDER BY page_no",
                                  (doc_id,)).fetchall()
        if [row["raw_text"] for row in stored] != pages:
            raise ValueError("round-trip mismatch")
        report.add("text_storage", "ok", "Страницы и читательская сессия сохранены и прочитаны во временной БД.",
                   seconds=round(time.perf_counter() - started, 3))
    except Exception:
        report.add("text_storage", "error", "Ошибка схемы или сохранения SQLite; проверьте app/db.py и data/schema.sql.")
        return
    started = time.perf_counter()
    token_count = sentence_count = 0
    try:
        for row in stored:
            page = row["raw_text"]
            payload = analyze.analyze_text_apertium(page)
            if not payload["tokens"] or not payload["paragraphs"]:
                raise ValueError("empty analysis")
            token_count += len(payload["tokens"])
            for token in payload["tokens"]:
                if page[token["start"]:token["end"]] != token["surface"]:
                    raise ValueError("invalid token selection")
            for paragraph in payload["paragraphs"]:
                for sentence in paragraph["sentences"]:
                    sentence_count += 1
                    if page[sentence["start"]:sentence["end"]] != sentence["text"]:
                        raise ValueError("invalid sentence selection")
            with db.get_db() as conn:
                conn.execute("INSERT INTO page_analysis(doc_id,page_no,payload,ts) VALUES(?,?,?,?)",
                             (doc_id, row["page_no"], json.dumps(payload, ensure_ascii=False), int(time.time())))
                saved = conn.execute("SELECT payload FROM page_analysis WHERE doc_id=? AND page_no=?",
                                     (doc_id, row["page_no"])).fetchone()
            if json.loads(saved["payload"]) != payload:
                raise ValueError("analysis round-trip mismatch")
        report.add("reader_analysis", "ok", "Локальный Apertium, границы слов/предложений и сохранение анализа работают.",
                   tokens=token_count, sentences=sentence_count, seconds=round(time.perf_counter() - started, 3))
    except Exception:
        report.add("reader_analysis", "error",
                   "Не прошёл локальный анализ или проверка выделений. Проверьте Apertium: .venv/bin/python scripts/setup_apertium.py.",
                   seconds=round(time.perf_counter() - started, 3))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="распознать одно изображение в Yandex OCR; максимум один повтор при временной ошибке (платный API)")
    parser.add_argument("--image", type=Path, help="отправить это фото вместо синтетической картинки; требует --live")
    parser.add_argument("--json", action="store_true", help="вывести отчёт в JSON")
    args = parser.parse_args(argv)
    if args.image and not args.live:
        parser.error("--image требует --live: фото будет отправлено в Yandex OCR")
    report = Report(args.live)
    try:
        with tempfile.TemporaryDirectory(prefix="kitapbu-check-ocr-") as directory:
            with isolated_settings(Path(directory)) as settings:
                from app import ingest, ocr

                status = ingest.status()
                provider = settings.ocr_provider if settings.ocr_provider in {"yandex", "tesseract"} else "unknown"
                report.add("configuration", "ok" if ocr.configured() else "error",
                           "Наличие API-ключа Yandex OCR; значения скрыты. YANDEX_FOLDER_ID для OCR не требуется.", provider=provider,
                           vision_key_present=bool(settings.yandex_vision_api_key.strip()),
                           fallback_key_present=bool(settings.yandex_api_key.strip()),
                           folder_present=bool(settings.yandex_folder_id.strip()))
                if provider == "unknown":
                    report.add("provider", "error", "OCR_PROVIDER должен быть yandex или tesseract.")
                elif provider != "yandex":
                    report.add("provider", "warning", "По умолчанию выбран Tesseract; в форме загрузки выберите Яндекс или задайте OCR_PROVIDER=yandex.")
                local_ready = bool(status["tesseract_available"])
                report.add("tesseract", "ok" if local_ready else ("error" if provider == "tesseract" else "warning"),
                           "Локальный запасной OCR для tat_cyrl.", available=local_ready)
                if args.live:
                    text = recognize_once(args, report, settings) if ocr.configured() else None
                    if text is None:
                        report.add("text_pipeline", "skip", "Цепочка после OCR не проверена: распознанный текст не получен.")
                else:
                    text = SAMPLE
                    report.add("yandex_request", "skip", "Без --live доступ к API и качество OCR не проверяются.")
                    report.add("text_source", "ok", "Проверка дальнейшей цепочки на локальном эталонном тексте.")
                if text is not None:
                    check_text_pipeline(text, report)
    except Exception:
        report.add("environment", "error", "Не удалось запустить проверку. Используйте .venv/bin/python и установите зависимости проекта.")
    report.output(args.json)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
