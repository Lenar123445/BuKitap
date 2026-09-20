"""Page splitting: a short page stays whole, a long one becomes balanced parts cut where the text pauses."""
import pytest

from app import ingest
from app.config import settings
from app.ingest import MAX_BOOK_PAGES, MAX_PAGES, split_page


def words(count, separator=" ", start=1):
    return separator.join(f"сүз{index}" for index in range(start, start + count))


def size(text):
    return len(text.split())


@pytest.mark.parametrize("cap", [1, 7, 150])
@pytest.mark.parametrize("total", [0, 1, 6, 7, 8, 149, 150, 151, 299, 300, 301, 1000])
def test_every_part_fits_the_cap_and_no_word_is_lost_or_duplicated(cap, total):
    text = words(total)

    parts = split_page(text, cap)

    assert all(0 < size(part) <= cap for part in parts) or (total == 0 and parts == [text])
    assert [word for part in parts for word in part.split()] == text.split()
    assert all(part == part.strip() for part in parts)
    if total <= cap:
        assert parts == [text]


def test_parts_are_balanced_not_greedy():
    assert [size(part) for part in split_page(words(300), 150)] == [150, 150]
    assert [size(part) for part in split_page(words(301), 150)] == [101, 100, 100]
    assert [size(part) for part in split_page(words(151), 150)] == [76, 75]


def test_a_paragraph_break_near_the_middle_wins_over_any_space():
    first, second = words(90), words(110, start=91)

    parts = split_page(first + "\n\n" + second, 150)

    assert parts == [first, second]


def test_a_sentence_end_wins_over_a_pdf_line_break_and_a_sentence_at_a_line_end_wins_over_both():
    # PDF text: a line break every seven words, none of them a paragraph.
    lines = [words(7, start=1 + 7 * line) for line in range(20)]
    text = "\n".join(lines)
    plain = split_page(text, 100)
    assert [size(part) for part in plain] == [70, 70] and plain[0].endswith("сүз70")

    def relined(tokens):
        return "\n".join(" ".join(tokens[7 * line:7 * line + 7]) for line in range(20))

    tokens = text.split()
    tokens[65] += "."  # a sentence ends mid-line at word 66; the line ends are words 63 and 70
    with_sentence = split_page(relined(tokens), 100)
    assert with_sentence[0].endswith("сүз66.") and size(with_sentence[0]) == 66

    tokens[65] = tokens[65].rstrip(".")
    tokens[62] += "."  # a sentence ends exactly at a line end, word 63
    at_line_end = split_page(relined(tokens), 100)
    assert at_line_end[0].endswith("сүз63.") and size(at_line_end[0]) == 63


def test_a_poem_is_cut_at_a_line_end_closest_to_the_balance_point():
    text = "\n".join(words(4, start=1 + 4 * line) for line in range(50))  # 200 words, 50 verses

    parts = split_page(text, 150)

    assert [size(part) for part in parts] == [100, 100]
    assert parts[0].endswith("сүз100") and parts[1].startswith("сүз101")
    assert "\n" not in (parts[0][-1], parts[1][0])


def test_leading_and_trailing_whitespace_never_reaches_a_part():
    text = "  \n" + words(200) + "\n\n  "

    parts = split_page(text, 150)

    assert len(parts) == 2 and all(part == part.strip() for part in parts)
    assert parts[0].startswith("сүз1") and parts[1].endswith("сүз200")


def test_a_cap_below_one_disables_splitting():
    text = words(400)
    assert split_page(text, 0) == [text]


def test_uploaded_text_keeps_form_feed_pages_and_splits_long_ones(monkeypatch):
    monkeypatch.setattr(settings, "page_words", 5)

    pages = ingest.extract_pages("story.txt", f"{words(7)}\f{words(2)}".encode())

    assert pages == [words(4), words(3, start=5), words(2)]


def test_pdf_pages_are_split_too_and_a_blank_scan_page_stays_a_page(monkeypatch):
    monkeypatch.setattr(settings, "page_words", 5)
    monkeypatch.setattr(ingest, "_pdf_pages", lambda content, provider=None: [words(12), ""])

    pages = ingest.extract_pages("book.pdf", b"%PDF-fake")

    assert pages == [words(4), words(4, start=5), words(4, start=9), ""]


def test_limits_apply_to_source_pages_and_to_the_split_result(monkeypatch):
    with pytest.raises(ValueError, match=f"{MAX_PAGES} страниц"):
        ingest.extract_pages("story.txt", "\f".join(["бит"] * (MAX_PAGES + 1)).encode())
    monkeypatch.setattr(settings, "page_words", 1)
    with pytest.raises(ValueError, match=f"{MAX_BOOK_PAGES} страниц"):
        ingest.extract_pages("story.txt", words(MAX_BOOK_PAGES + 1).encode())
    assert len(ingest.extract_pages("story.txt", words(MAX_BOOK_PAGES).encode())) == MAX_BOOK_PAGES


def scan_bytes(format_name="TIFF", count=2):
    import io
    from PIL import Image

    pages = [Image.new("RGB", (80, 60), "white") for _ in range(count)]
    content = io.BytesIO()
    pages[0].save(content, format=format_name, save_all=True, append_images=pages[1:])
    return content.getvalue()


def test_expired_upload_stops_before_decoding_and_does_not_leak_its_deadline(monkeypatch):
    monkeypatch.setattr(ingest, "_image_pages", lambda *args: pytest.fail("an expired upload decoded an image"))

    with pytest.raises(TimeoutError, match="Разделите"):
        ingest.extract_pages("scan.png", b"image", "yandex", deadline=0)

    assert ingest.extract_pages("story.txt", "Китап матур.".encode()) == ["Китап матур."]


@pytest.mark.parametrize("format_name", ["TIFF", "PDF"])
def test_expired_ocr_does_not_start_the_next_page_and_receives_remaining_budget(monkeypatch, format_name):
    from types import SimpleNamespace
    from app import ocr

    now = [10.0]
    calls = []
    monkeypatch.setattr(ingest, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def recognize(image, **options):
        calls.append(options)
        now[0] = 16.0
        return "Китап матур."

    monkeypatch.setattr(ocr, "recognize", recognize)
    with pytest.raises(TimeoutError, match="Разделите"):
        ingest.extract_pages("scan." + format_name.lower(), scan_bytes(format_name), "yandex", deadline=15)

    assert calls == [{"timeout": 5.0, "allow_empty": True}]


@pytest.mark.parametrize("format_name", ["TIFF", "PDF"])
def test_yandex_blank_page_does_not_discard_the_other_pages(monkeypatch, format_name):
    from app import ocr

    results = iter(["Китап матур.", ""])

    def recognize(image, *, allow_empty=False):
        assert allow_empty
        return next(results)

    monkeypatch.setattr(ocr, "recognize", recognize)
    assert ingest.extract_pages("scan." + format_name.lower(), scan_bytes(format_name), "yandex") == ["Китап матур.", ""]


def test_yandex_all_blank_pages_still_report_no_text(monkeypatch):
    from app import ocr

    monkeypatch.setattr(ocr, "recognize", lambda image, **options: "")
    with pytest.raises(ValueError, match="не найден текст"):
        ingest.extract_pages("scan.tiff", scan_bytes(), "yandex")


def test_single_photo_keeps_the_default_empty_text_error_contract(monkeypatch):
    from app import ocr

    def recognize(image):
        raise ValueError("Яндекс OCR не обнаружил текст.")

    monkeypatch.setattr(ocr, "recognize", recognize)
    with pytest.raises(ValueError, match="не обнаружил"):
        ingest.extract_pages("scan.tiff", scan_bytes(count=1), "yandex")


def test_local_ocr_subprocess_is_limited_by_the_same_upload_deadline(monkeypatch):
    from types import SimpleNamespace

    now = [10.0]
    timeouts = []
    monkeypatch.setattr(ingest, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(ingest, "status", lambda: {"tesseract_available": True})
    monkeypatch.setattr(ingest, "_tesseract", lambda: "tesseract")

    def run(command, **options):
        timeouts.append(options["timeout"])
        now[0] = 16.0
        return SimpleNamespace(stdout="Китап матур.")

    monkeypatch.setattr(ingest.subprocess, "run", run)
    with pytest.raises(TimeoutError, match="Разделите"):
        ingest.extract_pages("scan.tiff", scan_bytes(), "tesseract", deadline=15)

    assert timeouts == [5.0]


def test_yandex_configuration_is_distinct_from_api_availability(monkeypatch):
    from app import ocr

    monkeypatch.setattr(ingest, "_tesseract", lambda: None)
    monkeypatch.setattr(settings, "ocr_provider", "yandex")
    monkeypatch.setattr(ocr, "configured", lambda: True)

    status = ingest.status()
    assert status["yandex_configured"] is True
    assert status["available"] is None
    assert status["yandex_api_status"] == "unverified"
