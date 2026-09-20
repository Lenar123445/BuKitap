import json
import urllib.error

import pytest

from app.config import settings
from app.db import get_db, init_db, language_revision
from app.morph import Token
from scripts import seed_lemmas as lemmas

LEXC = """
!! comment line
LEXICON N1
китап:китап N1 ; ! "book"
Кемерово:Кемерово N1 ; !
кара%-каршы:кара%-каршы A1 ; !
әле% һаман% да:әле% һаман% да ADV ; ! "still" Use/MT
Булат:Булат NP-ANT-M ; !
ике% йөз:ике% йөз NUM ;
а:а N1 ;
мы:%~мы QST ;
бар:бар V-TV-IR ; !
йөгер:йөгер V-IV-IR ;
тиз:тиз ADV ;
COP-I ;
мәктәп2:мәктәп2 N1 ;
памятливость:памятливость N1-RUS ;
китап:китап N1 ; ! duplicate entry
"""


def token(surface, lemma, pos, unknown=False):
    return Token(surface, lemma, pos, [], unknown, False, 0, len(surface))


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "lemmas.db")
    monkeypatch.setattr(lemmas, "SEED", tmp_path / "lemmas.json")
    monkeypatch.setattr(lemmas, "SOURCE_FILE", tmp_path / "lemmas.source.json")
    init_db()
    with get_db() as db:
        db.execute("INSERT INTO lexicon(lemma,pos,level,translation_ru,source) VALUES('китап','n',1,'книга','manual')")
        db.execute("INSERT INTO documents(id,title) VALUES(1,'Book')")
        db.execute("INSERT INTO pages(doc_id,page_no,raw_text) VALUES(1,1,'Урманда матур китаплар. Алсу хэх.')")
    monkeypatch.setattr(lemmas.morph, "analyze", lambda text: [
        token("Урманда", "Урман", "n"), token("матур", "матур", "adj"), token("китаплар", "китап", "n"),
        token("Алсу", "Алсу", "np"), token("хэх", None, None, unknown=True),
    ])
    return tmp_path


def test_lexc_parser_keeps_content_words_and_drops_names_numerals_and_multiword_entries():
    assert lemmas.lexc_lemmas(LEXC) == [
        {"lemma": "бар", "pos": "v"}, {"lemma": "йөгер", "pos": "v"}, {"lemma": "кара-каршы", "pos": "adj"},
        {"lemma": "кемерово", "pos": "n"}, {"lemma": "китап", "pos": "n"}, {"lemma": "тиз", "pos": "adv"},
    ]


def test_import_adds_only_missing_pairs_from_both_sources_and_is_idempotent(database):
    (database / "lemmas.json").write_text(json.dumps([{"lemma": "китап", "pos": "n"}, {"lemma": "белем", "pos": "n"}]))

    added = lemmas.import_seed()
    revision = language_revision()
    again = lemmas.import_seed()

    assert added == {"dictionary": 1, "documents": 2}
    assert again == {"dictionary": 0, "documents": 0} and language_revision() == revision
    with get_db() as db:
        rows = {row["lemma"]: dict(row) for row in db.execute("SELECT * FROM lexicon")}
    assert set(rows) == {"китап", "белем", "урман", "матур"}
    assert rows["китап"]["level"] == 1 and rows["китап"]["translation_ru"] == "книга" and rows["китап"]["source"] == "manual"
    assert (rows["белем"]["level"], rows["белем"]["level_source"], rows["белем"]["translation_ru"]) == (6, "dictionary-default", None)
    assert rows["белем"]["source"] == f"apertium-tat@{lemmas.REVISION}"
    assert (rows["урман"]["level_source"], rows["урман"]["source"]) == ("text-default", "documents")
    assert rows["матур"]["pos"] == "adj"


def test_import_without_a_seed_file_still_adds_document_lemmas(database, capsys):
    assert lemmas.main(["import"]) == 0

    captured = capsys.readouterr()
    assert "run fetch first" in captured.err and "added 2" in captured.out


def test_fetch_writes_seed_and_provenance(database, monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return LEXC.encode("utf-8")

    monkeypatch.setattr(lemmas.urllib.request, "urlopen", lambda request, timeout: Response())

    assert lemmas.main(["fetch"]) == 0

    seed = json.loads((database / "lemmas.json").read_text())
    provenance = json.loads((database / "lemmas.source.json").read_text())
    assert len(seed) == 6 and provenance["entries"] == 6
    assert provenance["revision"] == lemmas.REVISION and provenance["license"] == "GPL-3.0"
    assert len(provenance["source_sha256"]) == 64


def test_fetch_reports_a_network_failure_instead_of_crashing(database, monkeypatch, capsys):
    def refuse(request, timeout):
        raise urllib.error.URLError("proxy down")

    monkeypatch.setattr(lemmas.urllib.request, "urlopen", refuse)

    assert lemmas.main(["fetch"]) == 1
    assert "could not fetch" in capsys.readouterr().err and not (database / "lemmas.json").exists()
