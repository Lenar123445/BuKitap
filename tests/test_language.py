import asyncio
import json
import subprocess
from dataclasses import asdict

import pytest

from app import analyze, ingest, lexicon, morph, translate, tugantel
from app.config import settings
from app.db import get_db, init_db


@pytest.fixture
def language_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "language.db")
    monkeypatch.setattr(settings, "yandex_api_key", "")
    monkeypatch.setattr(settings, "yandex_folder_id", "")
    init_db()
    fixture = tmp_path / "morphology.json"
    fixture.write_text(json.dumps({
        "китап": {"lemma": "китап", "pos": "n", "tags": ["<sg>"]},
        "китаплар": {"lemma": "китап", "pos": "n", "tags": ["<pl>"]},
        "матур": {"lemma": "матур", "pos": "adj", "tags": []},
    }), encoding="utf-8")
    monkeypatch.setattr(morph, "FIXTURES_PATH", fixture)
    monkeypatch.setattr(morph, "_binary", lambda: None)
    monkeypatch.setattr(translate, "FIXTURES_PATH", tmp_path / "translations.json")
    with get_db() as db:
        db.executemany(
            "INSERT INTO lexicon(lemma,pos,level,freq_rank,translation_ru) VALUES(?,?,?,?,?)",
            [("китап", "n", 2, 200, "книга"), ("матур", "adj", 3, 300, "красивый"),
             ("яз", "n", 2, 50, "весна"), ("яз", "v", 2, 800, "писать")],
        )
        db.execute("INSERT INTO morph_rules(tag,title_ru,allomorphs,explanation_ru) VALUES('<pl>','Множественное число','-лар / -ләр','Предметов несколько.')")
    return tmp_path


def test_fixture_only_recognizes_explicit_forms(language_db):
    text = "Китап, китаплар! китапчы 42 матур."
    tokens = morph.analyze(text)
    assert [token.surface for token in tokens] == ["Китап", "китаплар", "китапчы", "матур"]
    assert tokens[1].tags == ["<pl>"]
    assert tokens[2].unknown and tokens[2].lemma is None
    assert all(text[token.start:token.end] == token.surface for token in tokens)


def test_apertium_ambiguity_and_unknown_offsets(language_db):
    text = "Яз китаплар кырлыбрак."
    stream = "^Яз/яз<v><imp>/яз<n><sg>$ ^китаплар/китап<n><pl><nom>/китап<n><pl>$ ^*кырлыбрак$^./.<sent>$"
    tokens = morph.parse_stream(stream, text)
    assert tokens[0].pos == "n"  # Equal tag counts: frequent noun wins.
    assert tokens[0].ambiguous
    assert tokens[1].tags == ["<pl>"]  # Fewer tags win first.
    assert tokens[2].unknown
    assert all(text[token.start:token.end] == token.surface for token in tokens)


@pytest.mark.parametrize("provider", ["apertium", "tugantel"])
def test_incomplete_provider_output_keeps_gaps_and_multiword_units(provider):
    text = "  Ике сүз һәм ахыр юк."
    if provider == "apertium":
        tokens = morph.parse_stream("^Ике сүз/ике<n>$ ^ахыр/ахыр<n>$", text)
    else:
        tokens = morph.parse_tugantel([
            tugantel.Unit("ике сүз", [tugantel.Reading("ике", "n", [])]),
            tugantel.Unit("ахыр", [tugantel.Reading("ахыр", "n", [])]),
        ], text)
    assert [token.surface for token in tokens] == ["Ике сүз", "һәм", "ахыр", "юк"]
    assert [token.unknown for token in tokens] == [False, True, False, True]
    assert all(text[token.start:token.end] == token.surface for token in tokens)


@pytest.mark.parametrize("provider", ["apertium", "tugantel"])
def test_partial_word_from_provider_does_not_hide_the_original_word(provider):
    text = "китаплар китап"
    if provider == "apertium":
        tokens = morph.parse_stream("^китап/китап<n>$ ^китап/китап<n>$", text)
    else:
        tokens = morph.parse_tugantel([
            tugantel.Unit("китап", [tugantel.Reading("китап", "n", [])]),
            tugantel.Unit("китап", [tugantel.Reading("китап", "n", [])]),
        ], text)
    assert [(token.surface, token.start, token.unknown) for token in tokens] == [
        ("китап", 0, False), ("китаплар", 0, True), ("китап", 9, False),
    ]


def test_batch_analyzer_runs_once_for_entire_text(language_db, monkeypatch, tmp_path):
    binary = tmp_path / "tat.automorf.bin"
    binary.touch()
    monkeypatch.setattr(morph, "_binary", lambda: binary)
    monkeypatch.setattr(morph.shutil, "which", lambda executable: "/usr/bin/lt-proc")
    calls = []

    def run(command, **kwargs):
        calls.append(kwargs["input"])
        return subprocess.CompletedProcess(command, 0, "^китап/китап<n><sg>$ ^матур/матур<adj>$", "")

    monkeypatch.setattr(morph.subprocess, "run", run)
    tokens = morph.analyze("китап матур")
    assert len(calls) == 1 and calls[0] == "китап матур"
    assert len(tokens) == 2 and not any(token.unknown for token in tokens)


def test_dictionary_requires_exact_lemma_and_pos(language_db):
    found = lexicon.lookup_many([("китап", "n"), ("китап", "v"), ("китаплар", "n")])
    assert list(found) == [("китап", "n")]
    with get_db() as db:
        db.executemany("INSERT INTO simplify VALUES(?,?,?,?,?,?)", [
            ("матур", "adj", "гүзәл", 2, 0.99, 0),
            ("матур", "adj", "әйбәт", 1, 0.7, 1),
        ])
    assert lexicon.simplifications([("матур", "adj")])[("матур", "adj")]["simple_lemma"] == "әйбәт"


def test_page_offsets_keep_whitespace_and_unknown_level(language_db):
    text = "  Китап матур. Китаплар!  \n\n   кырлыбрак.\n"
    result = analyze.analyze_text(text)
    assert len(result["paragraphs"]) == 2
    for paragraph in result["paragraphs"]:
        assert text[paragraph["start"]:paragraph["end"]] == paragraph["text"]
        for sentence in paragraph["sentences"]:
            assert text[sentence["start"]:sentence["end"]] == sentence["text"]
        for token in paragraph["tokens"]:
            assert text[token["start"]:token["end"]] == token["surface"]
    assert result["tokens"][-1]["unknown"] and result["tokens"][-1]["level"] is None
    assert result["stats"]["unknown_rate"] == 0.25
    assert result["stats"]["level_hist"] == {"2": 2, "3": 1}


def test_many_paragraphs_keep_all_tokens_in_their_original_spans(language_db):
    text = "\r\n \r\n".join(["  Китап матур. Китаплар!  "] * 80) + "\n\n кырлыбрак."
    result = analyze.analyze_text(text)
    assert len(result["paragraphs"]) == 81
    grouped = []
    for paragraph in result["paragraphs"]:
        expected = [token for token in result["tokens"]
                    if paragraph["start"] <= token["start"] and token["end"] <= paragraph["end"]]
        assert paragraph["tokens"] == expected
        grouped.extend(paragraph["tokens"])
    assert grouped == result["tokens"]


def test_page_cache_refreshes_after_dictionary_change(language_db):
    with get_db() as db:
        doc_id=db.execute("INSERT INTO documents(title,page_count) VALUES('cache',1)").lastrowid
        db.execute("INSERT INTO pages VALUES(?,1,'Китап матур.')",(doc_id,))
    first=analyze.analyze_page(doc_id,1)
    with get_db() as db:
        db.execute("UPDATE lexicon SET translation_ru='книга (обновлено)' WHERE lemma='китап'")
    second=analyze.analyze_page(doc_id,1)
    assert second['language_revision'] != first['language_revision']
    assert second['tokens'][0]['translation_ru']=='книга (обновлено)'


def test_analysis_cache_is_invalidated_when_page_changes(language_db, monkeypatch):
    with get_db() as db:
        doc_id = db.execute("INSERT INTO documents(title,page_count) VALUES('Test',1)").lastrowid
        db.execute("INSERT INTO pages VALUES(?,1,'Китап.')", (doc_id,))
    first = analyze.analyze_page(doc_id, 1)
    with get_db() as db:
        db.execute("UPDATE pages SET raw_text='Матур.' WHERE doc_id=?", (doc_id,))
    second = analyze.analyze_page(doc_id, 1)
    assert first["text"] == "Китап." and second["text"] == "Матур."

    def forbidden(_):
        raise AssertionError("Cached analysis must not run the analyzer")

    monkeypatch.setattr(analyze, "analyze_text", forbidden)
    assert analyze.analyze_page(doc_id, 1) == second


@pytest.mark.parametrize("payload", ["[]", "null", "42", '"old cache"'])
def test_non_object_analysis_cache_is_rebuilt(language_db, payload):
    with get_db() as db:
        doc_id = db.execute("INSERT INTO documents(title,page_count) VALUES('Test',1)").lastrowid
        db.execute("INSERT INTO pages VALUES(?,1,'Китап.')", (doc_id,))
        db.execute("INSERT INTO page_analysis VALUES(?,1,?,0)", (doc_id, payload))
    assert analyze.analyze_page(doc_id, 1)["text"] == "Китап."


@pytest.mark.parametrize("change", ["delete", "update"])
def test_analysis_does_not_save_stale_cache_after_page_changes(language_db, monkeypatch, change):
    with get_db() as db:
        doc_id = db.execute("INSERT INTO documents(title,page_count) VALUES('Test',1)").lastrowid
        db.execute("INSERT INTO pages VALUES(?,1,'Китап.')", (doc_id,))
    original = analyze.analyze_text

    def page_changes_during_analysis(text):
        result = original(text)
        with get_db() as db:
            if change == "delete":
                db.execute("DELETE FROM documents WHERE id=?", (doc_id,))
            else:
                db.execute("UPDATE pages SET raw_text='Матур.' WHERE doc_id=?", (doc_id,))
        return result

    monkeypatch.setattr(analyze, "analyze_text", page_changes_during_analysis)
    analyze.analyze_page(doc_id, 1)
    with get_db() as db:
        assert db.execute("SELECT 1 FROM page_analysis WHERE doc_id=?", (doc_id,)).fetchone() is None


def test_morphology_uses_rule_table_without_inventing_explanations(language_db, monkeypatch):
    monkeypatch.setattr(morph, "analyze", lambda _: [morph.Token("китаплар", "китап", "n", ["<pl>", "<missing>"], False, False, 0, 8)])
    token = morph.explain("китаплар")["tokens"][0]
    assert token["lemma_ru"] == "книга"
    assert token["breakdown"][1]["part"] == "-лар"
    assert token["breakdown"][1]["note"] == "Предметов несколько."
    assert token["breakdown"][2]["title"] == "Грамматическая характеристика"
    assert token["breakdown"][2]["part"] == ""
    assert token["breakdown"][2]["tag"] == "<missing>"


def test_morphology_hides_raw_technical_tag_and_labels_lemma(language_db, monkeypatch):
    monkeypatch.setattr(
        morph,
        "analyze",
        lambda _: [morph.Token("язылган", "яз", "v", ["<tv>", "<pass>", "<gpr_past>"], False, False, 0, 7)],
    )
    with get_db() as db:
        db.execute(
            """INSERT OR REPLACE INTO lexicon(lemma,pos,level,translation_ru,source,updated_at)
               VALUES('яз','v',1,'писать','test',0)"""
        )
        db.executemany(
            """INSERT OR REPLACE INTO morph_rules(tag,category,title_ru,allomorphs,explanation_ru)
               VALUES(?,?,?,?,?)""",
            [
                ("<tv>", "часть речи", "Переходный глагол", "", "Глагол может иметь прямой объект."),
                ("<pass>", "залог", "Страдательный залог", "-ыл / -ел / -л", "Действие совершается над предметом или лицом."),
                ("<gpr_past>", "время", "Прошедшая форма на -ган/-гән", "-ган / -гән / -кан / -кән", "В зависимости от контекста форма может быть сказуемым или причастием."),
            ],
        )
    token = morph.explain("язылган")["tokens"][0]
    assert token["breakdown"][0]["title"] == "Лемма"
    tv = next(item for item in token["breakdown"] if item.get("tag") == "<tv>")
    assert tv["part"] == ""
    assert tv["title"] == "Переходный глагол"
    assert tv["example"] == "яз — писать"
    past = next(item for item in token["breakdown"] if item.get("tag") == "<gpr_past>")
    assert past["part"] == "-ган"
    assert "причаст" in past["note"].casefold()



def test_morphology_shows_pos_card_for_uninflected_word(language_db, monkeypatch):
    monkeypatch.setattr(
        morph,
        "analyze",
        lambda _: [morph.Token("турында", "турында", "post", [], False, False, 0, 7)],
    )
    with get_db() as db:
        db.execute(
            """INSERT OR REPLACE INTO lexicon(lemma,pos,level,translation_ru,source,updated_at)
               VALUES('турында','post',1,'о','test',0)"""
        )
        db.execute(
            """INSERT OR REPLACE INTO morph_rules(tag,category,title_ru,allomorphs,explanation_ru,example_tt,example_ru)
               VALUES('<post>','часть речи','Послелог','','Служебное слово после существительного.','китап турында','о книге')"""
        )
    token = morph.explain("турында")["tokens"][0]
    pos = next(item for item in token["breakdown"] if item.get("kind") == "pos")
    assert pos["tag"] == "<post>"
    assert pos["part"] == ""
    assert pos["title"] == "Послелог"
    assert pos["example"] == "турында — о"


def test_nom_rule_explains_zero_ending(language_db, monkeypatch):
    monkeypatch.setattr(
        morph,
        "analyze",
        lambda _: [morph.Token("китап", "китап", "n", ["<nom>"], False, False, 0, 5)],
    )
    with get_db() as db:
        db.execute(
            """INSERT OR REPLACE INTO morph_rules(tag,category,title_ru,allomorphs,explanation_ru)
               VALUES('<nom>','падеж','Основной падеж','∅','Нулевое окончание: отдельного суффикса нет.')"""
        )
    token = morph.explain("китап")["tokens"][0]
    nom = next(item for item in token["breakdown"] if item.get("tag") == "<nom>")
    assert nom["part"] == "∅"
    assert "нулевое окончание" in nom["note"].casefold()

def test_translation_uses_context_and_directional_cache(language_db):
    translate.FIXTURES_PATH.write_text(json.dumps({"Китап матур.": "Книга красивая."}), encoding="utf-8")
    result = asyncio.run(translate.selection_translation("Китап", "Китап матур."))
    assert result["word"]["translation"] == "книга"
    assert result["sentence_ru"] == "Книга красивая."
    translate.FIXTURES_PATH.unlink()
    assert asyncio.run(translate.translate_text("Китап матур.")) == "Книга красивая."
    assert asyncio.run(translate.translate_text("Китап матур.", "ru-tt")) is None
    unavailable = asyncio.run(translate.selection_translation("кырлыбрак", "кырлыбрак"))
    assert unavailable["word"]["unknown"] and unavailable["translation"] is None


def test_translation_handles_network_failure(language_db, monkeypatch):
    import httpx

    monkeypatch.setattr(settings, "yandex_api_key", "test")
    monkeypatch.setattr(settings, "yandex_folder_id", "folder")

    async def fail(*args, **kwargs):
        raise httpx.ConnectError("unavailable")

    monkeypatch.setattr(httpx.AsyncClient, "post", fail)
    assert asyncio.run(translate.translate_text("Китап.")) is None


def test_ingest_text_pages_and_limits(language_db, monkeypatch):
    assert ingest.extract_pages("story.txt", "Беренче бит.\fИкенче бит.".encode()) == ["Беренче бит.", "Икенче бит."]
    for name, content in [("story.txt", b""), ("story.exe", b"text"), ("story.txt", b"\xff"), ("story.txt", b"a\0b")]:
        with pytest.raises(ValueError):
            ingest.extract_pages(name, content)
    monkeypatch.setattr(settings, "max_upload_mb", 1)
    with pytest.raises(ValueError, match="1 МБ"):
        ingest.extract_pages("story.txt", b"x" * (1024 * 1024 + 1))


def test_image_requires_tatar_cyrillic_ocr(language_db, monkeypatch):
    import io
    from PIL import Image

    stream = io.BytesIO()
    Image.new("RGB", (100, 100), "white").save(stream, format="PNG")
    monkeypatch.setattr(ingest, "status", lambda: {"available": False, "tesseract_available": False,
                                                    "provider": "tesseract", "yandex_configured": False})
    with pytest.raises(ValueError, match="кириллицы"):
        ingest.extract_pages("page.png", stream.getvalue())


def test_pdf_text_layer_does_not_need_ocr(language_db, monkeypatch):
    # A minimal real PDF with a text layer (no additional test dependency).
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    content = b"BT /F1 12 Tf 72 720 Td (Hello book) Tj ET"
    objects.append(b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream")
    data = b"%PDF-1.4\n"
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"
    start = len(data)
    data += b"xref\n0 6\n0000000000 65535 f \n"
    data += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:])
    data += f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode()

    def forbidden(_):
        raise AssertionError("Text-layer PDF should not invoke OCR")

    monkeypatch.setattr(ingest, "_ocr", forbidden)
    assert ingest.extract_pages("story.pdf", data) == ["Hello book"]


@pytest.mark.parametrize("format_name,extension", [("PNG", ".png"), ("PDF", ".pdf")])
def test_real_tatar_ocr_image_and_scanned_pdf_when_installed(language_db, format_name, extension):
    import io
    from pathlib import Path
    from PIL import Image, ImageDraw, ImageFont

    if not ingest.status()["available"]:
        pytest.skip("Tatar Cyrillic OCR is not installed")
    font_path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    if not font_path.is_file():
        pytest.skip("The test's Cyrillic font is not installed")
    image = Image.new("RGB", (1800, 600), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(str(font_path), 64)
    draw.multiline_text((90, 90), "Әминә китап укый.\nБакчада чәчәкләр үсә.\nКошлар матур сайрый.", fill="black", font=font, spacing=35)
    content = io.BytesIO()
    image.save(content, format=format_name, resolution=180)
    pages = ingest.extract_pages("ocr-test" + extension, content.getvalue())
    assert len(pages) == 1
    assert "Әминә китап укый" in pages[0]
    assert "чәчәкләр үсә" in pages[0]


def test_yandex_ocr_request_and_response(language_db, monkeypatch):
    import io
    import json
    import httpx
    from PIL import Image
    from app import ocr

    monkeypatch.setattr(settings, "yandex_vision_api_key", "")
    monkeypatch.setattr(settings, "yandex_api_key", "test-key")
    monkeypatch.setattr(settings, "yandex_folder_id", "folder")
    captured = {}

    def handler(request: httpx.Request):
        captured["authorization"] = request.headers.get("Authorization")
        captured["folder"] = request.headers.get("x-folder-id")
        captured["logging"] = request.headers.get("x-data-logging-enabled")
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"result": {"textAnnotation": {"fullText": "Әминә китап укый."}}})

    image = Image.new("RGB", (100, 100), "white")
    result = ocr.recognize(image, transport=httpx.MockTransport(handler))
    assert result == "Әминә китап укый."
    assert captured["authorization"] == "Api-Key test-key"
    assert captured["folder"] is None  # API-key auth uses the service account's folder.
    assert captured["logging"] == "false"
    assert captured["body"]["languageCodes"] == ["tt", "ru"]
    assert captured["body"]["model"] == "page"
    assert captured["body"]["mimeType"].startswith("image/")


def test_tugantel_ambiguity_prefers_known_frequent_lexicon_reading(monkeypatch):
    units = [tugantel.Unit("бар", [
        tugantel.Reading("бар", "mod", []),
        tugantel.Reading("бар", "n", ["<sg>"]),
        tugantel.Reading("бар", "v", ["<imp>"]),
    ])]
    monkeypatch.setattr(morph, "lookup_many", lambda pairs: {
        ("бар", "n"): {"freq_rank": 100},
        ("бар", "v"): {"freq_rank": 500},
    })
    token = morph.parse_tugantel(units, "бар")[0]
    assert token.lemma == "бар" and token.pos == "n"
    assert token.ambiguous
