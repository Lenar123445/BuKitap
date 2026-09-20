"""Extract uploaded text, PDF pages and images within predictable limits."""

from __future__ import annotations

from contextvars import ContextVar
import io
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from app.config import settings

MAX_PAGES = 80
# Source pages longer than PAGE_WORDS are split, so a 300 000-character text may end as ~300 reader pages.
MAX_BOOK_PAGES = 300
MAX_TEXT_CHARS = 300_000
MAX_PAGE_CHARS = 40_000
MAX_IMAGE_PIXELS = 24_000_000
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}
ROOT = Path(__file__).resolve().parents[1]
LOCAL_RUNTIME = ROOT / ".runtime/root"
_deadline: ContextVar[float | None] = ContextVar("ingest_deadline", default=None)


def _remaining_time() -> float | None:
    """Share one upload budget across pages and stop a timed-out worker cooperatively."""
    deadline = _deadline.get()
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Распознавание документа заняло слишком много времени. Разделите его на несколько файлов.")
    return remaining


def _tesseract() -> str | None:
    configured = getattr(settings, "tesseract_bin", "")
    if configured:
        return shutil.which(str(configured))
    installed = shutil.which("tesseract")
    local = LOCAL_RUNTIME / "usr/bin/tesseract"
    return installed or (str(local) if local.is_file() else None)


def _ocr_env() -> dict[str, str]:
    environment = os.environ.copy()
    library = LOCAL_RUNTIME / "usr/lib/x86_64-linux-gnu"
    if library.is_dir():
        environment["LD_LIBRARY_PATH"] = str(library) + (":" + environment["LD_LIBRARY_PATH"] if environment.get("LD_LIBRARY_PATH") else "")
    tessdata = ROOT / "data/tessdata"
    if (tessdata / "tat_cyrl.traineddata").is_file():
        environment.setdefault("TESSDATA_PREFIX", str(tessdata))
    return environment


def status() -> dict:
    executable = _tesseract()
    languages = []
    if executable:
        remaining = _remaining_time()
        try:
            result = subprocess.run([executable, "--list-langs"], capture_output=True, text=True,
                                    timeout=min(5, remaining) if remaining is not None else 5, check=True, env=_ocr_env())
            languages = result.stdout.splitlines()[1:]
        except (OSError, subprocess.SubprocessError):
            pass
    language = getattr(settings, "tesseract_lang", "tat_cyrl")
    available = bool(executable and language == "tat_cyrl" and language in languages)
    from app.ocr import configured
    yandex_configured = configured()
    selected_available = (None if yandex_configured else False) if settings.ocr_provider == "yandex" else available
    return {"available": selected_available,
            "provider": settings.ocr_provider, "language": language, "languages": languages,
            "tesseract_available": available, "yandex_configured": yandex_configured,
            "yandex_api_status": "unverified" if yandex_configured else "not_configured"}


def _ocr(image, provider=None, *, allow_empty=False) -> str:
    remaining = _remaining_time()
    provider = provider or settings.ocr_provider
    if provider == "yandex":
        from app.ocr import recognize
        options = {"timeout": remaining} if remaining is not None else {}
        if allow_empty:
            options["allow_empty"] = True
        try:
            text = recognize(image, **options)
        finally:
            _remaining_time()
        return text
    if provider != "tesseract":
        raise ValueError("Выберите распознавание на компьютере или Яндекс OCR.")
    if image.width * image.height > MAX_IMAGE_PIXELS:
        raise ValueError("Изображение слишком большое. Уменьшите его до 24 мегапикселей.")
    ocr_status = status()
    _remaining_time()
    if not ocr_status.get("tesseract_available", ocr_status.get("available", False)):
        raise ValueError("Распознавание фото пока недоступно: нужен OCR для татарской кириллицы. Загрузите TXT или PDF с текстовым слоем.")
    from PIL import ImageOps

    with tempfile.TemporaryDirectory(prefix="kitapbu-ocr-") as directory:
        path = Path(directory) / "page.png"
        ImageOps.exif_transpose(image).convert("RGB").save(path)
        try:
            remaining = _remaining_time()
            result = subprocess.run(
                [_tesseract(), str(path), "stdout", "-l", "tat_cyrl", "--psm", "3"],
                capture_output=True, text=True, encoding="utf-8", timeout=min(45, remaining) if remaining is not None else 45,
                check=True, env=_ocr_env(),
            )
        except subprocess.TimeoutExpired as exc:
            _remaining_time()
            raise ValueError("Распознавание заняло слишком много времени. Попробуйте фото одной страницы меньшего размера.") from exc
        except TimeoutError:
            raise
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("Не удалось распознать страницу. Попробуйте более чёткое фото.") from exc
    _remaining_time()
    return result.stdout.strip()


def _text_pages(content: bytes) -> list[str]:
    try:
        text = content.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError as exc:
        raise ValueError("Сохраните текстовый файл в кодировке UTF-8.") from exc
    if "\x00" in text:
        raise ValueError("Файл не похож на обычный текст UTF-8.")
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError("Слишком большой текст. Максимум — 300 000 символов.")
    pages = [page.strip() for page in text.split("\f") if page.strip()]
    if len(pages) > MAX_PAGES:
        raise ValueError(f"Максимум — {MAX_PAGES} страниц в одном документе.")
    return pages


_WORD = re.compile(r"\S+")
_SENTENCE_END = re.compile(r"[.!?…][»”\"')\]]*$")
_BLANK_LINE = re.compile(r"\n[ \t]*\n")


def _boundary_rank(word: str, gap: str) -> int:
    """Lower is a better place to end a page: paragraph, sentence at a line end, sentence, line, space."""
    sentence = bool(_SENTENCE_END.search(word))
    if _BLANK_LINE.search(gap):
        return 0
    if "\n" in gap:
        return 1 if sentence else 3
    return 2 if sentence else 4


def split_page(text: str, cap: int) -> list[str]:
    """Split one source page into balanced parts of at most `cap` words, cutting where the text already pauses.

    A page is the unit the reader sees and the model rewrites in one go, so a shorter page is a faster one.
    `cap` below 1 disables splitting.
    """
    words = list(_WORD.finditer(text))
    if cap < 1 or len(words) <= cap:
        return [text]
    parts, start, first = [], words[0].start(), 0
    while len(words) - first > cap:
        remaining = len(words) - first
        target = math.ceil(remaining / math.ceil(remaining / cap))
        best = None
        for count in range(max(1, target - target // 4), min(cap, target + target // 4) + 1):
            last = words[first + count - 1]
            rank = _boundary_rank(last.group(), text[last.end():words[first + count].start()])
            if best is None or (rank, abs(count - target)) < best[0]:
                best = ((rank, abs(count - target)), count)
        count = best[1]
        parts.append(text[start:words[first + count - 1].end()])
        first += count
        start = words[first].start()
    parts.append(text[start:].rstrip())
    return parts


def _repaginate(pages: list[str]) -> list[str]:
    cap = int(getattr(settings, "page_words", 150))
    return [part for page in pages for part in split_page(page, cap)]


def _pdf_pages(content: bytes, provider=None) -> list[str]:
    try:
        import pdfplumber
    except ImportError as exc:
        raise ValueError("Чтение PDF пока недоступно. Загрузите текстовый файл.") from exc
    pages = []
    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            if len(pdf.pages) > MAX_PAGES:
                raise ValueError(f"Максимум — {MAX_PAGES} страниц в одном документе.")
            for page in pdf.pages:
                _remaining_time()
                text = page.extract_text(x_tolerance=2, y_tolerance=3) or ""
                _remaining_time()
                if not text.strip():
                    # Bound raster allocation before asking the PDF renderer.
                    if page.width * page.height * (180 / 72) ** 2 > MAX_IMAGE_PIXELS:
                        raise ValueError("Размер страницы PDF слишком большой для распознавания.")
                    text = _ocr(page.to_image(resolution=180).original, provider, allow_empty=len(pdf.pages) > 1)
                _remaining_time()
                pages.append(text.strip())
                if len(text) > MAX_PAGE_CHARS or sum(map(len, pages)) > MAX_TEXT_CHARS:
                    raise ValueError("В PDF слишком много текста. Разделите документ на несколько файлов.")
    except (ValueError, TimeoutError):
        raise
    except Exception as exc:
        raise ValueError("Не удалось прочитать PDF. Проверьте, что файл не повреждён и не защищён паролем.") from exc
    return pages


def _image_pages(content: bytes, provider=None) -> list[str]:
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError as exc:
        raise ValueError("Чтение изображений пока недоступно. Загрузите текстовый файл.") from exc
    try:
        with Image.open(io.BytesIO(content)) as image:
            count = getattr(image, "n_frames", 1)
            if count > MAX_PAGES:
                raise ValueError(f"Максимум — {MAX_PAGES} страниц в одном документе.")
            pages = []
            for index in range(count):
                _remaining_time()
                image.seek(index)
                pages.append(_ocr(image, provider, allow_empty=count > 1))
                _remaining_time()
                if sum(map(len, pages)) > MAX_TEXT_CHARS:
                    raise ValueError("В изображениях слишком много текста. Разделите документ на несколько файлов.")
            return pages
    except TimeoutError:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Не удалось прочитать изображение. Попробуйте JPG или PNG меньшего размера.") from exc


def extract_pages(filename: str, content: bytes, ocr_provider=None, *, deadline: float | None = None) -> list[str]:
    token = _deadline.set(deadline)
    try:
        _remaining_time()
        pages = _extract_pages(filename, content, ocr_provider)
        _remaining_time()
        return pages
    finally:
        _deadline.reset(token)


def _extract_pages(filename: str, content: bytes, ocr_provider=None) -> list[str]:
    limit = int(getattr(settings, "max_upload_mb", 20))
    if not content:
        raise ValueError("Файл пустой.")
    if len(content) > limit * 1024 * 1024:
        raise ValueError(f"Файл слишком большой. Максимум — {limit} МБ.")
    extension = Path(filename or "").suffix.lower()
    if extension == ".txt":
        pages = _text_pages(content)
    elif extension == ".pdf":
        pages = _pdf_pages(content, ocr_provider)
    elif extension in IMAGE_EXTENSIONS:
        pages = _image_pages(content, ocr_provider)
    else:
        raise ValueError("Поддерживаются PDF, TXT и изображения JPG, PNG, WebP, TIFF или BMP.")
    _remaining_time()
    if not pages or not any(page.strip() for page in pages):
        raise ValueError("В файле не найден текст. Для скана попробуйте более чёткое фото страницы.")
    pages = _repaginate(pages)
    if len(pages) > MAX_BOOK_PAGES:
        raise ValueError(f"Слишком длинный текст: больше {MAX_BOOK_PAGES} страниц. Разделите документ на несколько файлов.")
    if any(len(page) > MAX_PAGE_CHARS for page in pages) or sum(map(len, pages)) > MAX_TEXT_CHARS:
        raise ValueError("Слишком много текста. Разделите документ на несколько файлов.")
    return pages
