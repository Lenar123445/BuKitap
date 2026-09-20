"""Critical invariants: originals, answer secrecy and isolated progress."""

import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3

import pytest

from app import adapt, quiz, scoring
from app.llm.factory import ResilientProvider


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    conn = sqlite3.connect(path)
    conn.executescript((Path(__file__).resolve().parents[1] / "schema.sql").read_text())
    conn.execute("INSERT INTO users(id,login,pw_hash) VALUES(1,'reader','test')")
    conn.execute("INSERT INTO user_state(user_id) VALUES(1)")
    conn.execute("INSERT INTO documents(id,title) VALUES(1,'Book')")
    conn.execute("INSERT INTO reading_sessions(id,user_id,doc_id) VALUES(1,1,1)")
    conn.execute("INSERT INTO pages(doc_id,page_no,raw_text) VALUES(1,1,'Китаплар матур.')")
    conn.executemany("INSERT INTO morph_rules(tag,category,title_ru,title_tt,explanation_ru) VALUES(?,?,?,?,?)", [
        ("<pl>", "число", "Множественное число", "Күплек сан", "Показывает, что предметов несколько."),
        ("<sg>", "число", "Единственное число", "Берлек сан", "Один предмет."),
    ])
    conn.commit()
    conn.close()
    @contextmanager
    def db():
        connection = sqlite3.connect(path)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
    monkeypatch.setattr(adapt, "get_db", db)
    monkeypatch.setattr(adapt, "language_revision", lambda: "0")
    monkeypatch.setattr(quiz, "get_db", db)
    return db


def token(word="Китаплар", **overrides):
    return {"surface": word, "lemma": word.casefold(), "pos": "n", "tags": ["<pl>"],
            "start": 0, "end": len(word), "level": 4, "unknown": False, "ambiguous": False,
            "translation_ru": "книга", **overrides}


def analysis(text, tokens):
    return {"text": text, "tokens": tokens, "paragraphs": [{"start": 0, "end": len(text),
            "text": text, "tokens": tokens, "sentences": [{"start": 0, "end": len(text), "text": text}]}]}


def test_axes_and_targeted_comment_are_independent():
    baseline = scoring.knobs({"level": 2, "rate_concrete": .5, "rate_gist": .5, "rate_grammar": .5})
    grammar = scoring.knobs({"level": 2, "rate_concrete": .5, "rate_gist": .5, "rate_grammar": .1})
    assert grammar["lexical_threshold"] == baseline["lexical_threshold"]
    assert grammar["max_sentence_words"] == baseline["max_sentence_words"]
    assert grammar["morph_hint_fraction"] > baseline["morph_hint_fraction"]
    targeted = scoring.knobs({"level": 2}, "не понял суффикс")
    assert targeted["w_lex"] == baseline["w_lex"] / 2
    assert targeted["mode"] == "targeted"


def test_ema_and_isolation(database):
    with database() as conn:
        updated = scoring.update_answer(conn, 1, "concrete", True)
        assert updated["rate_concrete"] == pytest.approx(.65)
        assert updated["rate_gist"] == .5
        global_before = dict(conn.execute("SELECT * FROM user_state WHERE user_id=1").fetchone())
        assert global_before["rate_concrete"] == pytest.approx(.65)
        conn.execute("UPDATE reading_sessions SET isolated=1 WHERE id=1")
        updated = scoring.update_answer(conn, 1, "concrete", False)
        assert updated["rate_concrete"] == pytest.approx(.455)
        assert dict(conn.execute("SELECT * FROM user_state WHERE user_id=1").fetchone()) == global_before
        for _ in range(30):
            updated = scoring.update_answer(conn, 1, "concrete", True)
        assert 0 <= updated["rate_concrete"] <= 1
        assert 1 <= updated["level"] <= 6


def test_global_progress_uses_current_global_state(database):
    with database() as conn:
        conn.execute("UPDATE user_state SET rate_gist=.9 WHERE user_id=1")
        scoring.update_answer(conn, 1, "gist", True)
        value = conn.execute("SELECT rate_gist FROM user_state WHERE user_id=1").fetchone()[0]
        assert value == pytest.approx(.93)


@pytest.mark.parametrize("gate", [1, 2, 3, 4, 5, 6, 7])
def test_validation_rejects_each_gate_in_order(monkeypatch, gate):
    original, candidate = "Катлаулы сүз", "Гади сүзләр"
    before = analysis(original, [token("Катлаулы", level=4)])
    after = analysis(candidate, [token("Гади", level=2)])
    forbidden = set()
    if gate == 1:
        after["tokens"][0]["unknown"] = True
    elif gate == 2:
        forbidden = {"гади"}
    elif gate == 3:
        original += " 42"
    elif gate == 4:
        before["tokens"][0]["pos"] = "np"
    elif gate == 6:
        candidate *= 3
    elif gate == 7:
        after["tokens"][0]["level"] = 4
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda text: before if text == original else after)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .7 if gate == 5 else .95)
    valid, failed, _ = adapt.validate(original, candidate, forbidden)
    assert not valid
    assert failed == gate


def test_missing_embeddings_and_fixture_morphology_cannot_claim_validation(monkeypatch):
    before, after = analysis("Катлаулы сүз", [token(level=4)]), analysis("Гади сүзләр", [token(level=2)])
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda text: before if text == before["text"] else after)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: None)
    assert adapt.validate(before["text"], after["text"])[1] == 5
    after["morphology"] = {"mode": "fixtures"}
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .95)
    assert adapt.validate(before["text"], after["text"])[1] == 1


def test_repeated_help_on_one_page_reads_it_one_level_down_without_counting_an_answer():
    calm = scoring.knobs({"level": 3.0, "page_help": scoring.HELP_THRESHOLD - 1})
    struggling = scoring.knobs({"level": 3.0, "page_help": scoring.HELP_THRESHOLD})

    assert calm["level"] == 3.0 and struggling["level"] == 2.0
    assert struggling["lexical_threshold"] == calm["lexical_threshold"] - 1
    assert scoring.knobs({"level": 1.0, "page_help": 9})["level"] == 1.0
    nudged = scoring._advance({"level": 3.0, "rate_concrete": 0.5, "attempts_concrete": 4}, "concrete", False, count_attempt=False)
    assert nudged["rate_concrete"] == pytest.approx(0.35) and nudged["attempts_concrete"] == 4


def test_a_gloss_that_merely_repeats_the_word_is_not_shown():
    name = token("Булат", lemma="булат", translation_ru="булат", level=3, end=5)
    word = token("сукмак", lemma="сукмак", translation_ru="тропинка", level=4, start=6, end=12)
    glosses, _ = adapt._hints(analysis("Булат сукмак", [name, word]), scoring.knobs({"level": 1.0}))
    assert [gloss["surface"] for gloss in glosses] == ["сукмак"]


def test_full_validation_passes_only_after_all_checks(monkeypatch):
    before, after = analysis("Катлаулы сүз", [token(level=4)]), analysis("Гади сүзләр", [token(level=2)])
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda text: before if text == before["text"] else after)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .95)
    assert adapt.validate(before["text"], after["text"])[:2] == (True, None)



def test_validation_rejects_noop_when_source_is_already_within_threshold(monkeypatch):
    text = "Китапта урманнар, елгалар һәм кошлар турында язылган."
    before = analysis(text, [
        token("Китапта", level=1), token("урманнар", level=2), token("елгалар", level=2),
        token("һәм", level=1), token("кошлар", level=2), token("турында", level=1), token("язылган", level=1),
    ])
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda value: before)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .99)
    assert adapt.validate(text, text, lexical_threshold=3)[1] == 7


def test_validation_rejects_more_complex_rewrite_below_threshold(monkeypatch):
    original = "Китапта кошлар турында язылган."
    candidate = "Китапта кошлар турында сүз алып барылган."
    before = analysis(original, [
        token("Китапта", level=1), token("кошлар", level=2), token("турында", level=1), token("язылган", level=1),
    ])
    after = analysis(candidate, [
        token("Китапта", level=1), token("кошлар", level=2), token("турында", level=1),
        token("сүз", level=1), token("алып", level=2), token("барылган", level=2),
    ])
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda value: before if value == original else after)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .95)
    assert adapt.validate(original, candidate, lexical_threshold=3)[1] == 7


def test_validation_accepts_lexical_improvement_when_median_is_unchanged(monkeypatch):
    original = "Бу гаять зур һәм әһәмиятле китап булган."
    candidate = "Бу китап зур һәм мөһим."
    before = analysis(original, [
        token("Бу", level=1), token("гаять", level=4), token("зур", level=1),
        token("һәм", level=1), token("әһәмиятле", level=3), token("китап", level=1),
        token("булган", level=1),
    ])
    after = analysis(candidate, [
        token("Бу", level=1), token("китап", level=1), token("зур", level=1),
        token("һәм", level=1), token("мөһим", level=1),
    ])
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda text: before if text == original else after)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .95)
    assert adapt.validate(original, candidate, lexical_threshold=3)[:2] == (True, None)

def test_offline_original_and_comment_cache_are_preserved(database, monkeypatch):
    text = "Китаплар матур."
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda value: analysis(value, [token(level=5)]))
    monkeypatch.setattr(adapt, "_prompt", lambda *args: ("system", "user", set()))
    monkeypatch.setattr(adapt, "get_provider", lambda: ResilientProvider())
    monkeypatch.setattr(adapt.settings, "llm_provider", "mock")
    result = asyncio.run(adapt.adapt_page(1, 1, 1, {"level": 2}))
    assert result["text"] == result["original"] == text
    assert not result["validated"]
    assert result["glosses"][0]["translation_ru"] == "книга"
    cached = asyncio.run(adapt.adapt_page(1, 1, 1, {"level": 2}))
    assert cached["cached"]
    targeted = asyncio.run(adapt.adapt_page(1, 1, 1, {"level": 2}, "не понял число"))
    assert not targeted["cached"]
    assert targeted["knobs"]["w_lex"] == result["knobs"]["w_lex"] / 2
    with database() as conn:
        assert conn.execute("SELECT count(*) FROM adaptations").fetchone()[0] == 2


def _offline_page(monkeypatch):
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda value: analysis(value, [token(level=5)]))
    monkeypatch.setattr(adapt, "_prompt", lambda *args: ("system", "user", set()))
    monkeypatch.setattr(adapt, "get_provider", lambda: ResilientProvider())


def test_local_and_cloud_runs_do_not_share_an_adaptation_cache_entry(database, monkeypatch):
    _offline_page(monkeypatch)
    assert not asyncio.run(adapt.adapt_page(1, 1, 1, {"level": 2}))["cached"]

    monkeypatch.setattr(adapt.settings, "ai_token_active", True)
    monkeypatch.setattr(adapt.settings, "ai_api_token", "test-secret-token")
    assert not asyncio.run(adapt.adapt_page(1, 1, 1, {"level": 2}))["cached"]

    monkeypatch.setattr(adapt.settings, "ai_token_active", False)
    assert asyncio.run(adapt.adapt_page(1, 1, 1, {"level": 2}))["cached"]
    with database() as conn:
        assert conn.execute("SELECT count(*) FROM adaptations").fetchone()[0] == 2


def test_rotating_the_cloud_token_does_not_throw_away_the_adaptation_cache(database, monkeypatch):
    _offline_page(monkeypatch)
    monkeypatch.setattr(adapt.settings, "ai_token_active", True)
    monkeypatch.setattr(adapt.settings, "ai_api_token", "first-token")
    assert not asyncio.run(adapt.adapt_page(1, 1, 1, {"level": 2}))["cached"]

    monkeypatch.setattr(adapt.settings, "ai_api_token", "second-token")
    assert asyncio.run(adapt.adapt_page(1, 1, 1, {"level": 2}))["cached"]


def test_partial_page_failure_returns_whole_original_with_original_offsets(database, monkeypatch):
    text = "Китаплар матур.\n\nКитаплар матур."
    with database() as conn:
        conn.execute("UPDATE pages SET raw_text=?", (text,))
    original_tokens = [token(level=5), token(level=5, start=17, end=25)]
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda value: analysis(value, original_tokens))
    calls = 0
    async def mixed(value, *args, **kwargs):
        nonlocal calls
        calls += 1
        return {"text": "Китап." if calls == 1 else value, "glosses": [], "morph_hints": [],
                "validated": calls == 1, "fail_stage": None if calls == 1 else 5}
    monkeypatch.setattr(adapt, "adapt_text", mixed)
    result = asyncio.run(adapt.adapt_page(1, 1, 1, {"level": 2}))
    assert result["text"] == result["original"] == text
    assert result["mode"] == "gloss" and not result["validated"]
    assert result["glosses"][1]["start"] == original_tokens[1]["start"]


def test_page_timeout_returns_and_records_original(database, monkeypatch):
    text = "Китаплар матур."
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda value: analysis(value, [token(level=5)]))
    monkeypatch.setattr(adapt, "PAGE_GENERATION_TIMEOUT", .001)
    async def slow(*args, **kwargs):
        await asyncio.sleep(1)
    monkeypatch.setattr(adapt, "adapt_text", slow)
    result = asyncio.run(adapt.adapt_page(1, 1, 1, {"level": 2}))
    assert result["text"] == text
    assert not result["validated"]
    assert "времени" in result["message"]
    with database() as conn:
        cached = conn.execute("SELECT result FROM adaptations").fetchone()[0]
        assert json.loads(cached)["text"] == text


def test_grammar_has_one_correct_option_and_no_public_answer_key(database):
    question = quiz.grammar_question(analysis("Китаплар", [token()]))
    assert question is not None
    assert question["generated_by"] == "rules"
    assert sum(o["id"] == question["correct_id"] for o in question["options"]) == 1
    assert "предметов несколько" in question["explanation"]
    public = quiz.public_questions([question])[0]
    assert "correct_id" not in public and "explanation" not in public
    assert quiz.grammar_question(analysis("Китаплар", [token(ambiguous=True)])) is None


def test_preseeded_comprehension_questions_gain_one_grammar_question(database, monkeypatch):
    with database() as conn:
        for axis in ("concrete", "gist"):
            conn.execute("INSERT INTO quiz_questions(doc_id,page_no,axis,prompt,options,correct_id,language) VALUES(1,1,?,?,?,?,'ru')",
                         (axis, "Вопрос", json.dumps([{"id": "a", "text": "Ответ"}]), "a"))
    monkeypatch.setattr(quiz.analyze, "analyze_page", lambda *_: analysis("Китаплар", [token()]))
    questions = asyncio.run(quiz.ensure_questions(1, 1))
    assert {q["axis"] for q in questions} == {"concrete", "gist", "grammar"}
    again = asyncio.run(quiz.ensure_questions(1, 1))
    assert len(again) == 3
    assert [q["id"] for q in questions] == [q["id"] for q in again]


def test_grammar_is_saved_before_slow_comprehension_generation(database, monkeypatch):
    monkeypatch.setattr(quiz.analyze, "analyze_page", lambda *_: analysis("Китаплар", [token()]))
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        class SlowProvider:
            async def complete(self, *args, **kwargs):
                entered.set()
                await release.wait()
                return ""
        monkeypatch.setattr(quiz, "get_provider", lambda: SlowProvider())
        task = asyncio.create_task(quiz.ensure_questions(1, 1))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            assert [q['axis'] for q in quiz.load_questions(1, 1)] == ['grammar']
            assert not task.done()
        finally:
            release.set()
            await task
    asyncio.run(run())


def test_generated_duplicate_answers_are_rejected():
    question = {"axis": "gist", "prompt": "Фикер?", "explanation": "Причина", "correct_id": "a",
                "options": [{"id": key, "text": text} for key, text in zip("abcd", ["Китап", "китап!", "Алма", "Су"])]}
    assert quiz.validate_question(question, {}) is None


def test_llm_failover_and_health_checks_are_throttled(monkeypatch):
    class BrokenProvider:
        checks = 0
        async def health(self):
            self.checks += 1
            return True
        async def complete(self, *args, **kwargs):
            raise TimeoutError
    primary = BrokenProvider()
    provider = ResilientProvider(primary)
    async def run():
        assert await provider.complete("system", "user") == ""
        assert await provider.complete("system", "user") == ""
    asyncio.run(run())
    assert provider.offline
    assert primary.checks == 1


def test_tugantel_is_accepted_as_full_morphology(monkeypatch):
    before = analysis("Катлаулы сүз", [token(level=4)])
    after = analysis("Гади сүзләр", [token(level=2)])
    after["morphology"] = {"mode": "tugantel"}
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda text: before if text == before["text"] else after)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .95)
    assert adapt.validate(before["text"], after["text"])[:2] == (True, None)
