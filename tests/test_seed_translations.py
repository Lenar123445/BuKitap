import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from app.config import settings
from app.db import get_db, init_db, language_revision
from scripts import seed_dictionary as dictionary
from scripts import seed_translations as mt

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "mt.db")
    monkeypatch.setattr(settings, "yandex_api_key", "test-key")
    monkeypatch.setattr(settings, "yandex_folder_id", "test-folder")
    monkeypatch.setattr(mt, "SEED", tmp_path / "yandex.json")
    monkeypatch.setattr(mt, "SOURCE_FILE", tmp_path / "yandex.source.json")
    monkeypatch.setattr(mt.time, "sleep", lambda seconds: None)
    init_db()
    with get_db() as db:
        db.executemany("INSERT INTO lexicon(lemma,pos,level,freq_rank,translation_ru,source) VALUES(?,?,?,?,?,?)", [
            ("китап", "n", 1, 4, "книга", "apertium-tat-rus@x"),
            ("сукмак", "n", 3, None, "", "wiki"),
            ("урман", "n", 2, 50, None, "wiki"),
            ("Булат", "np", 3, 10, None, "wiki"),
            ("һәм", "cnjcoo", 1, 1, None, "wiki"),
        ])
    return tmp_path


def mock_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def yandex_ok(translations):
    return httpx.Response(200, json={"translations": [{"text": text} for text in translations]})


@pytest.mark.parametrize("lemma, raw, expected", [
    ("китап", " Книга. ", "книга"),
    ("урман", "«Лес»", "лес"),
    ("сүз", "Слово, речь", "слово, речь"),
    ("сукмак", "Сукмак", None),
    ("китап", "book", None),
    ("китап", "книга (book)", None),
    ("бер", "", None),
    ("бер", "...", None),
    ("бер", "лес\nполе", None),
    ("бер", "о" * 61, None),
])
def test_quality_filter_accepts_clean_cyrillic_glosses_only(lemma, raw, expected):
    assert mt.clean_translation(lemma, raw) == expected


def test_batches_split_by_lemma_count_and_by_characters():
    pairs = [(f"сүз{index}", "n") for index in range(10)]

    by_count = mt.batches(pairs, max_items=4, max_chars=10_000)
    by_chars = mt.batches(pairs, max_items=100, max_chars=8)
    oversized = mt.batches([("а" * 20, "n"), ("б", "n")], max_items=100, max_chars=8)

    assert [len(batch) for batch in by_count] == [4, 4, 2]
    assert [len(batch) for batch in by_chars] == [2] * 5
    assert [len(batch) for batch in oversized] == [1, 1]
    assert [pair for batch in by_count for pair in batch] == pairs
    assert mt.batches([]) == []


def test_verbs_are_sent_as_verbal_nouns_when_the_generator_knows_them(monkeypatch):
    forms = {("кит", "v", "<iv><ger><nom>"): "китү", ("эшлә", "v", "<tv><ger><nom>"): "эшләү",
             ("ит", "vaux", "<ger><nom>"): "итү"}
    monkeypatch.setattr(mt.morph, "generate", lambda lemma, pos, tags: forms.get((lemma, pos, "".join(tags))))

    assert [mt.query_text(lemma, pos) for lemma, pos in [("кит", "v"), ("эшлә", "v"), ("ит", "vaux"),
                                                         ("юкбул", "v"), ("китап", "n")]] \
        == ["китү", "эшләү", "итү", "юкбул", "китап"]


def test_fetch_keys_a_verb_by_its_stem_and_filters_against_the_sent_form(seeded, monkeypatch):
    monkeypatch.setattr(mt.morph, "generate", lambda lemma, pos, tags: "китү" if "<iv>" in tags else None)
    with get_db() as db:
        db.execute("DELETE FROM lexicon WHERE pos='n' AND (translation_ru IS NULL OR translation_ru='')")
        db.execute("INSERT INTO lexicon(lemma,pos,level,source) VALUES('кит','v',1,'wiki')")
    sent = []

    def handler(request):
        sent.extend(json.loads(request.content)["texts"])
        return yandex_ok(["Уйти"])

    summary = mt.fetch(None, None, client=mock_client(handler))

    assert sent == ["китү"] and summary["accepted"] == 1 and summary["characters"] == 4
    assert json.loads((seeded / "yandex.json").read_text()) == [{"lemma": "кит", "pos": "v", "translation_ru": "уйти"}]
    assert mt.clean_translation("китү", "китү") is None


def test_pending_pairs_skip_translated_rows_names_and_function_words(seeded):
    assert mt.pending_pairs(None, None) == [("урман", "n"), ("сукмак", "n")]
    assert mt.pending_pairs(1, None) == [("урман", "n")]
    assert mt.pending_pairs(None, ["adj"]) == []


def test_fetch_resumes_from_the_seed_file_and_imports_only_empty_rows(seeded):
    (seeded / "yandex.json").write_text(json.dumps([{"lemma": "урман", "pos": "n", "translation_ru": "лес"}]))
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Api-Key test-key"
        return yandex_ok(["Тропинка." for _ in json.loads(request.content)["texts"]])

    summary = mt.fetch(None, None, client=mock_client(handler))
    filled = mt.import_seed()

    assert len(requests) == 1 and json.loads(requests[0].content)["texts"] == ["сукмак"]
    assert summary == {"sent": 1, "accepted": 1, "rejected": 0, "characters": 6, "seconds": summary["seconds"]}
    assert json.loads((seeded / "yandex.json").read_text()) == [
        {"lemma": "сукмак", "pos": "n", "translation_ru": "тропинка"},
        {"lemma": "урман", "pos": "n", "translation_ru": "лес"},
    ]
    assert json.loads((seeded / "yandex.source.json").read_text())["count"] == 2
    assert filled["filled"] == 2
    with get_db() as db:
        rows = {row["lemma"]: dict(row) for row in db.execute("SELECT * FROM lexicon")}
    assert rows["сукмак"]["translation_ru"] == "тропинка" and rows["сукмак"]["translation_source"] == "yandex-mt"
    assert rows["урман"]["translation_ru"] == "лес" and rows["урман"]["translation_source"] == "yandex-mt"
    assert rows["китап"]["translation_ru"] == "книга" and rows["китап"]["translation_source"] is None


def test_fetch_records_rejects_as_null_so_they_are_never_paid_for_twice(seeded):
    calls = []

    def handler(request):
        calls.append(1)
        return yandex_ok(json.loads(request.content)["texts"])

    summary = mt.fetch(None, None, client=mock_client(handler))
    filled = mt.import_seed()
    resumed = mt.fetch(None, None, client=mock_client(handler))

    assert summary["accepted"] == 0 and summary["rejected"] == 2 and filled["filled"] == 0
    assert resumed["sent"] == 0 and len(calls) == 1
    assert {row["translation_ru"] for row in json.loads((seeded / "yandex.json").read_text())} == {None}
    assert json.loads((seeded / "yandex.source.json").read_text())["rejected"] == 2


def test_fetch_stops_at_once_on_a_refused_request(seeded):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(401, json={"code": 16, "message": "The token is invalid"})

    with pytest.raises(mt.YandexError, match="HTTP 401"):
        mt.fetch(None, None, client=mock_client(handler))

    assert len(calls) == 1 and not (seeded / "yandex.json").exists()


def test_fetch_retries_throttling_then_gives_up(seeded, monkeypatch):
    statuses = []

    def flaky(request):
        statuses.append(1)
        return httpx.Response(429) if len(statuses) == 1 else yandex_ok(["лес", "тропа"])

    assert mt.fetch(None, None, client=mock_client(flaky))["accepted"] == 2
    assert len(statuses) == 2

    monkeypatch.setattr(mt, "RETRIES", 2)
    with pytest.raises(mt.YandexError, match="2 attempts"):
        mt.translate_batch(mock_client(lambda request: httpx.Response(503)), ["урман"])


def test_fetch_requires_credentials_and_main_reports_the_refusal(seeded, monkeypatch, capsys):
    monkeypatch.setattr(settings, "yandex_api_key", "")

    assert mt.main(["fetch"]) == 1
    assert "YANDEX_API_KEY" in capsys.readouterr().err


def test_import_is_idempotent_and_ignores_unknown_lemmas(seeded):
    (seeded / "yandex.json").write_text(json.dumps([
        {"lemma": "китап", "pos": "n", "translation_ru": "том"},
        {"lemma": "урман", "pos": "n", "translation_ru": "лес"},
        {"lemma": "юкбул", "pos": "n", "translation_ru": "нет"},
        {"lemma": "сукмак", "pos": "n", "translation_ru": None},
    ]))

    first = mt.import_seed()
    revision = language_revision()
    second = mt.import_seed()

    assert first["filled"] == 1 and (first["before"], first["after"]) == (1, 2)
    assert second["filled"] == 0 and language_revision() == revision
    with get_db() as db:
        assert db.execute("SELECT translation_ru FROM lexicon WHERE lemma='китап'").fetchone()[0] == "книга"
        assert db.execute("SELECT count(*) FROM lexicon").fetchone()[0] == 5


def test_stats_and_import_run_from_the_command_line(seeded, capsys):
    (seeded / "yandex.json").write_text(json.dumps([{"lemma": "урман", "pos": "n", "translation_ru": "лес"}]))

    assert mt.main(["import"]) == 0
    assert mt.main(["stats"]) == 0

    out = capsys.readouterr().out
    assert "filled 1" in out and "lexicon 5, with translation 2, without 3" in out


def test_migration_adds_translation_source_and_marks_dictionary_glosses(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "legacy.db")
    legacy = sqlite3.connect(settings.db_path)
    legacy.executescript((ROOT / "data/schema.sql").read_text(encoding="utf-8"))
    legacy.executemany("INSERT INTO lexicon(lemma,pos,translation_ru,source) VALUES(?,?,?,?)", [
        ("китап", "n", "книга", "apertium-tat-rus@e5569234"),
        ("авыл", "n", "деревня", "manual"),
        ("урман", "n", None, "apertium-tat-rus@e5569234"),
    ])
    legacy.commit()
    legacy.close()

    init_db()
    revision = language_revision()
    init_db()

    with get_db() as db:
        sources = {row[0]: row[1] for row in db.execute("SELECT lemma, translation_source FROM lexicon")}
    assert sources == {"китап": "apertium-tat-rus", "авыл": None, "урман": None}
    assert language_revision() == revision


def test_dictionary_import_marks_its_translation_source(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "dictionary.db")
    pack = tmp_path / "pack.json"
    pack.write_text(json.dumps([{"lemma": "белем", "pos": "n", "translation_ru": "знание"}]))
    monkeypatch.setattr(dictionary, "PACK", pack)
    init_db()
    with get_db() as db:
        db.execute("INSERT INTO lexicon(lemma,pos,translation_ru,translation_source) VALUES('китап','n','книга','yandex-mt')")

    dictionary.import_pack()

    with get_db() as db:
        rows = {row[0]: row[1] for row in db.execute("SELECT lemma, translation_source FROM lexicon")}
    assert rows == {"белем": "apertium-tat-rus", "китап": "yandex-mt"}
