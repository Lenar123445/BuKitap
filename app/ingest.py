"""Extract uploaded text, PDF pages and images within predictable limits."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from app.config import settings

MAX_PAGES = 80
MAX_TEXT_CHARS = 300_000
MAX_PAGE_CHARS = 40_000
MAX_IMAGE_PIXELS = 24_000_000
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}
ROOT = Path(__file__).resolve().parents[1]
LOCAL_RUNTIME = ROOT / ".runtime/root"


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
        try:
            result = subprocess.run([executable, "--list-langs"], capture_output=True, text=True, timeout=5, check=True, env=_ocr_env())
            languages = result.stdout.splitlines()[1:]
        except (OSError, subprocess.SubprocessError):
            pass
    language = getattr(settings, "tesseract_lang", "tat_cyrl")
    available = bool(executable and language == "tat_cyrl" and language in languages)
    from app.ocr import configured
    return {"available": configured() if settings.ocr_provider == "yandex" else available,
            "provider": settings.ocr_provider, "language": language, "languages": languages,
            "tesseract_available": available, "yandex_configured": configured()}


def _ocr(image, provider=None) -> str:
    provider = provider or settings.ocr_provider
    if provider == "yandex":
        from app.ocr import recognize
        return recognize(image)
    if provider != "tesseract":
        raise ValueError("Выберите распознавание на компьютере или Яндекс OCR.")
    if image.width * image.height > MAX_IMAGE_PIXELS:
        raise ValueError("Изображение слишком большое. Уменьшите его до 24 мегапикселей.")
    ocr_status = status()
    if not ocr_status.get("tesseract_available", ocr_status.get("available", False)):
        raise ValueError("Распознавание фото пока недоступно: нужен OCR для татарской кириллицы. Загрузите TXT или PDF с текстовым слоем.")
    from PIL import ImageOps

    with tempfile.TemporaryDirectory(prefix="kitapbu-ocr-") as directory:
        path = Path(directory) / "page.png"
        ImageOps.exif_transpose(image).convert("RGB").save(path)
        try:
            result = subprocess.run(
                [_tesseract(), str(path), "stdout", "-l", "tat_cyrl", "--psm", "3"],
                capture_output=True, text=True, encoding="utf-8", timeout=45, check=True, env=_ocr_env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("Распознавание заняло слишком много времени. Попробуйте фото одной страницы меньшего размера.") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("Не удалось распознать страницу. Попробуйте более чёткое фото.") from exc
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
    pages = []
    for page in text.split("\f"):
        page = page.strip()
        while len(page) > 6000:
            split = page.rfind("\n\n", 2000, 6000)
            if split < 0:
                split = page.rfind(" ", 2000, 6000)
            if split < 0:
                split = 6000
            pages.append(page[:split].strip())
            page = page[split:].strip()
        if page:
            pages.append(page)
    return pages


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
                text = page.extract_text(x_tolerance=2, y_tolerance=3) or ""
                if not text.strip():
                    # Bound raster allocation before asking the PDF renderer.
                    if page.width * page.height * (180 / 72) ** 2 > MAX_IMAGE_PIXELS:
                        raise ValueError("Размер страницы PDF слишком большой для распознавания.")
                    text = _ocr(page.to_image(resolution=180).original, provider)
                pages.append(text.strip())
                if len(text) > MAX_PAGE_CHARS or sum(map(len, pages)) > MAX_TEXT_CHARS:
                    raise ValueError("В PDF слишком много текста. Разделите документ на несколько файлов.")
    except ValueError:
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
                image.seek(index)
                pages.append(_ocr(image, provider))
                if sum(map(len, pages)) > MAX_TEXT_CHARS:
                    raise ValueError("В изображениях слишком много текста. Разделите документ на несколько файлов.")
            return pages
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Не удалось прочитать изображение. Попробуйте JPG или PNG меньшего размера.") from exc


def extract_pages(filename: str, content: bytes, ocr_provider=None) -> list[str]:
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
    if not pages or not any(page.strip() for page in pages):
        raise ValueError("В файле не найден текст. Для скана попробуйте более чёткое фото страницы.")
    if len(pages) > MAX_PAGES:
        raise ValueError(f"Максимум — {MAX_PAGES} страниц в одном документе.")
    if any(len(page) > MAX_PAGE_CHARS for page in pages) or sum(map(len, pages)) > MAX_TEXT_CHARS:
        raise ValueError("Слишком много текста. Разделите документ на несколько файлов.")
    return pages
