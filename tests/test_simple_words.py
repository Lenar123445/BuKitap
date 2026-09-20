from app import lexicon
from app.config import settings
from app.db import get_db, init_db
from scripts import seed_simple_words


def test_a1_a2_words_become_simple_targets_and_only_approved_links_are_used(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "simple.db")
    init_db()
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO lexicon(lemma,pos,level,translation_ru,source) VALUES(?,?,?,?,?)",
            [
                ("гади", "adj", 1, "простой", "test"),
                ("катлаулы", "adj", 4, "сложный", "test"),
            ],
        )
    assert seed_simple_words.populate_simple_words() == 1
    with get_db() as conn:
        simple_id = conn.execute("SELECT id FROM simple_words WHERE lemma='гади' AND pos='adj'").fetchone()[0]
        conn.execute(
            "UPDATE lexicon SET simple_word_id=?,mapping_status='candidate' WHERE lemma='катлаулы' AND pos='adj'",
            (simple_id,),
        )
    assert lexicon.simplifications([("катлаулы", "adj")]) == {}
    with get_db() as conn:
        conn.execute("UPDATE lexicon SET mapping_status='approved' WHERE lemma='катлаулы' AND pos='adj'")
    result = lexicon.simplifications([("катлаулы", "adj")])
    assert result[("катлаулы", "adj")]["simple_lemma"] == "гади"
    assert result[("катлаулы", "adj")]["verified"] == 1


def test_exact_translation_candidates_are_review_only(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "candidate.db")
    init_db()
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO lexicon(lemma,pos,level,freq_rank,translation_ru,source) VALUES(?,?,?,?,?,?)",
            [
                ("уңай", "adj", 1, 10, "удобный", "test"),
                ("комфортлы", "adj", 4, 500, "удобный", "test"),
            ],
        )
    seed_simple_words.populate_simple_words()
    assert seed_simple_words.generate_candidates() == 1
    with get_db() as conn:
        row = conn.execute("SELECT mapping_status,simple_word_id FROM lexicon WHERE lemma='комфортлы'").fetchone()
        assert row["mapping_status"] == "candidate" and row["simple_word_id"] is not None
    assert lexicon.simplifications([("комфортлы", "adj")]) == {}
