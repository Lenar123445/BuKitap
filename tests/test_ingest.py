"""Page splitting: a short page stays whole, a long one becomes balanced parts cut where the text pauses."""
import pytest

from app import ingest
from app.config import settings
from app.ingest import MAX_BOOK_PAGES, MAX_PAGE_CHARS, MAX_PAGES, PAGE_CHARS, split_page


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


def prose(count):
    """Real Tatar sentences, so character-per-word density matches what readers actually upload."""
    import json
    from app.config import ROOT

    books = json.loads((ROOT / "fixtures/demo_books.json").read_text())
    text = " ".join(page["text"].replace("\n", " ") for book in books for page in book["pages"])
    repeated = (text + " ") * (count // len(text) + 2)
    return repeated[:count]


def test_a_long_txt_without_form_feeds_still_uploads_when_word_splitting_is_off(monkeypatch):
    """PAGE_WORDS=0 is documented as "не делить"; without a character bound it made every long TXT unuploadable."""
    monkeypatch.setattr(settings, "page_words", 0)
    text = prose(MAX_PAGE_CHARS * 2)

    pages = ingest.extract_pages("book.txt", text.encode())

    assert len(pages) > 1 and max(map(len, pages)) <= PAGE_CHARS
    assert "".join(page.split() and page or "" for page in pages)
    assert " ".join(" ".join(page.split()) for page in pages) == " ".join(text.split())


def test_one_enormous_token_is_cut_instead_of_sinking_the_upload():
    pages = ingest.extract_pages("blob.txt", ("a" * (MAX_PAGE_CHARS + 5000)).encode())

    assert max(map(len, pages)) <= PAGE_CHARS and "".join(pages) == "a" * (MAX_PAGE_CHARS + 5000)


def test_the_page_guard_never_fires_before_the_documented_character_limit():
    """README promises 300 000 characters; the page cap is a runaway guard, not a second product limit."""
    pages = ingest.extract_pages("book.txt", prose(299_000).encode())

    assert len(pages) <= MAX_BOOK_PAGES


def test_eighty_dense_pdf_pages_stay_within_the_page_guard(monkeypatch):
    page_text = " ".join(prose(4_000).split()[:543])
    monkeypatch.setattr(ingest, "_pdf_pages", lambda content, provider=None: [page_text] * MAX_PAGES)

    pages = ingest.extract_pages("book.pdf", b"%PDF-fake")

    assert len(pages) <= MAX_BOOK_PAGES
