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
            "text": text, "tokens": tokens, "sentences": [{"start": 0, "end": len(text), "text": text}]}],
            "morphology": {"mode": "apertium"}}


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
        # Gate 7 now rejects a rewrite that is harder than the source; an equally difficult one is
        # allowed, because reordering an inverted line is a simplification lexical counting cannot see.
        after["tokens"][0]["level"] = 5
    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", lambda text: before if text == original else after)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .7 if gate == 5 else .95)
    valid, failed, _ = adapt.validate(original, candidate, forbidden)
    assert not valid
    assert failed == gate


def test_an_equally_difficult_rewrite_passes_but_a_harder_one_does_not(monkeypatch):
    original, candidate = "Нәкъ Казан артында бардыр бер авыл.", "Казан артында бер авыл бар."
    before = analysis(original, [token("бардыр", lemma="бар", pos="v", level=4)])
    after = analysis(candidate, [token("бар", lemma="бар", pos="v", level=4)])
    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", lambda text: before if text == original else after)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .95)

    assert adapt.validate(original, candidate)[:2] == (True, None)

    after["tokens"][0]["level"] = 6
    assert adapt.validate(original, candidate)[1] == 7


def test_missing_embeddings_and_fixture_morphology_cannot_claim_validation(monkeypatch):
    before, after = analysis("Катлаулы сүз", [token(level=4)]), analysis("Гади сүзләр", [token(level=2)])
    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", lambda text: before if text == before["text"] else after)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: None)
    assert adapt.validate(before["text"], after["text"])[1] == 5
    after["morphology"] = {"mode": "fixtures"}
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .95)
    assert adapt.validate(before["text"], after["text"])[1] == 1


def test_repeated_help_on_one_page_reads_it_one_level_down_without_counting_an_answer():
    calm = scoring.knobs({"level": 3.0, "page_help": scoring.HELP_THRESHOLD - 1})
    struggling = scoring.knobs({"level": 3.0, "page_help": scoring.HELP_THRESHOLD})

    assert calm["level"] == 3.0 and struggling["level"] == 2.0
    assert struggling["lexical_threshold"] < calm["lexical_threshold"]
    assert scoring.knobs({"level": 1.0, "page_help": 9})["level"] == 1.0
    nudged = scoring._advance({"level": 3.0, "rate_concrete": 0.5, "attempts_concrete": 4}, "concrete", False, count_attempt=False)
    assert nudged["rate_concrete"] == pytest.approx(0.35) and nudged["attempts_concrete"] == 4


def test_a_gloss_that_merely_repeats_the_word_is_not_shown():
    name = token("Булат", lemma="булат", translation_ru="булат", level=3, end=5)
    word = token("сукмак", lemma="сукмак", translation_ru="тропинка", level=4, start=6, end=12)
    glosses, _ = adapt._hints(analysis("Булат сукмак", [name, word]), scoring.knobs({"level": 1.0}))
    assert [gloss["surface"] for gloss in glosses] == ["сукмак"]


def test_the_generator_inflects_a_replacement_and_declines_uncertain_output(monkeypatch, tmp_path):
    import subprocess
    from app import morph
    (tmp_path / "tat.automorf.bin").touch()
    (tmp_path / "tat.autogen.bin").touch()
    monkeypatch.setattr(morph, "_binary", lambda: tmp_path / "tat.automorf.bin")
    monkeypatch.setattr(morph, "_executable", lambda: "/usr/bin/lt-proc")
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs["input"]))
        return subprocess.CompletedProcess(command, 0, "җырлый\n" if "җырла" in kwargs["input"] else "#юл\n", "")

    monkeypatch.setattr(morph.subprocess, "run", run)
    assert morph.generate("җырла", "v", ["<tv>", "<prc_impf>"]) == "җырлый"
    assert calls[0][0][1] == "-g" and calls[0][0][2].endswith("tat.autogen.bin") and calls[0][1] == "^җырла<v><tv><prc_impf>$\n"
    assert morph.generate("юл", "n", []) is None


def _generator(lemma, pos, tags):
    forms = {"җырла": "җырлый", "юл": "юл", "бала": "баласына"}
    return None if "<iv>" in tags else forms.get(lemma)


def test_glosses_skip_one_letter_and_transliterated_machine_translations():
    assert not adapt._informative(token("әз", lemma="әз", translation_ru="н"))
    assert not adapt._informative(token("Биниһая", lemma="биниһая", translation_ru="бинихая"))
    assert not adapt._informative(token("Булат", lemma="булат", translation_ru="булат"))
    assert adapt._informative(token("сукмак", lemma="сукмак", translation_ru="тропинка"))


def test_full_validation_passes_only_after_all_checks(monkeypatch):
    before, after = analysis("Катлаулы сүз", [token(level=4)]), analysis("Гади сүзләр", [token(level=2)])
    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", lambda text: before if text == before["text"] else after)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .95)
    assert adapt.validate(before["text"], after["text"])[:2] == (True, None)



def test_validation_rejects_noop_when_source_is_already_within_threshold(monkeypatch):
    text = "Китапта урманнар, елгалар һәм кошлар турында язылган."
    before = analysis(text, [
        token("Китапта", level=1), token("урманнар", level=2), token("елгалар", level=2),
        token("һәм", level=1), token("кошлар", level=2), token("турында", level=1), token("язылган", level=1),
    ])
    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", lambda value: before)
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
    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", lambda value: before if value == original else after)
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
    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", lambda text: before if text == original else after)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .95)
    assert adapt.validate(original, candidate, lexical_threshold=3)[:2] == (True, None)


def test_prompt_exposes_all_hard_lemmas_but_only_forbids_reviewed_mappings(monkeypatch):
    from app import lexicon

    text = "Табигать һәм мөнәсәбәт"
    before = analysis(text, [
        token("Табигать", lemma="табигать", pos="n", level=4),
        token("мөнәсәбәт", lemma="мөнәсәбәт", pos="n", level=3),
    ])
    controls = {"lexical_threshold": 2.0, "max_sentence_words": 14}
    monkeypatch.setattr(
        lexicon,
        "simplifications",
        lambda pairs, **kwargs: {("мөнәсәбәт", "n"): {"simple_lemma": "бәйләнеш"}},
    )

    _, user, forbidden, _named = adapt._prompt(text, before, controls, "", "")

    assert "HARD LEMMAS:" in user
    assert "табигать" in user
    assert "мөнәсәбәт" in user
    assert "FORBIDDEN: мөнәсәбәт" in user
    assert "SUBSTITUTIONS: мөнәсәбәт → бәйләнеш" in user
    assert forbidden == {"мөнәсәбәт"}


def test_prompt_still_exposes_unmapped_hard_lemmas(monkeypatch):
    from app import lexicon

    text = "Көндәлек гадәт"
    before = analysis(text, [token("Көндәлек", lemma="көндәлек", pos="adj", level=3)])
    controls = {"lexical_threshold": 2.0, "max_sentence_words": 14}
    monkeypatch.setattr(lexicon, "simplifications", lambda pairs, **kwargs: {})

    _, user, forbidden, _named = adapt._prompt(text, before, controls, "", "")

    assert "HARD LEMMAS: көндәлек" in user
    assert "FORBIDDEN: none" in user
    assert "SUBSTITUTIONS: none" in user
    assert forbidden == set()

def test_offline_original_and_comment_cache_are_preserved(database, monkeypatch):
    text = "Китаплар матур."
    _offline_page(monkeypatch)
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
    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", lambda value: analysis(value, [token(level=5)]))
    monkeypatch.setattr(adapt, "_prompt", lambda *args, **kwargs: ("system", "user", set(), set()))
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
    # Two different lemmas: one gloss per lemma per block, so a repeated word would collapse.
    original_tokens = [token(level=5), token("Матурлык", level=5, start=17, end=25)]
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


def test_validation_uses_deterministic_apertium_not_ui_analysis(monkeypatch):
    before = analysis("Катлаулы сүз", [token(level=4)])
    after = analysis("Гади сүзләр", [token(level=2)])
    calls = []

    def deterministic(text):
        calls.append(text)
        return before if text == before["text"] else after

    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", deterministic)
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda text: pytest.fail("UI analyzer must not validate"))
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .95)

    assert adapt.validate(before["text"], after["text"])[:2] == (True, None)
    assert calls == [before["text"], after["text"]]


def test_validation_fails_closed_when_apertium_is_unavailable(monkeypatch):
    def unavailable(text):
        raise adapt.morph.ApertiumUnavailableError("missing")

    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", unavailable)
    assert adapt.validate("Катлаулы сүз", "Гади сүзләр")[1] == 1


def test_reviewed_word_is_checked_in_context_instead_of_as_a_sentence(monkeypatch):
    before = analysis("нәни", [token("нәни", pos="adj", level=3)])
    after = analysis("кечкенә", [token("кечкенә", pos="adj", level=1)])
    monkeypatch.setattr(adapt.analyze,"analyze_text_apertium",lambda t: before if t == "нәни" else after)
    monkeypatch.setattr(adapt,"_dictionary_candidate",lambda a: "кечкенә")
    pairs = []
    def similarity(a,b):
        pairs.append((a,b))
        return .95 if "бала" in a else .5
    monkeypatch.setattr(adapt,"semantic_similarity",similarity)
    # The replacement is 7/4 characters: a valid synonym must not fail the paragraph length rule.
    assert adapt.validate("нәни","кечкенә",context="Бу нәни бала.",context_start=3)[:2] == (True,None)
    assert pairs == [("Бу нәни бала.","Бу кечкенә бала.")]


def test_arbitrary_word_cannot_pass_only_because_surrounding_sentence_is_same(monkeypatch):
    before,after = analysis("күркәм",[token("күркәм",level=4)]),analysis("начар",[token("начар",level=1)])
    monkeypatch.setattr(adapt.analyze,"analyze_text_apertium",lambda t: before if t == "күркәм" else after)
    monkeypatch.setattr(adapt,"_dictionary_candidate",lambda a: None)
    calls=[]
    def similarity(a,b):
        calls.append((a,b))
        return .4 if a == "күркәм" else .99
    monkeypatch.setattr(adapt,"semantic_similarity",similarity)
    assert adapt.validate("күркәм","начар",context="Бу күркәм йорт.")[1] == 5
    assert calls == [("күркәм","начар")]


@pytest.mark.parametrize("source_level",[2,4])
def test_missing_dictionary_level_does_not_look_like_lexical_improvement(monkeypatch,source_level):
    before=analysis("катлаулы",[token("катлаулы",level=source_level)])
    after=analysis("сүз",[token("сүз",level=None)])
    monkeypatch.setattr(adapt.analyze,"analyze_text_apertium",lambda t: before if t == "катлаулы" else after)
    monkeypatch.setattr(adapt,"_dictionary_candidate",lambda a: None)
    monkeypatch.setattr(adapt,"semantic_similarity",lambda *_: .99)
    # Use similarly sized strings so this test reaches the complexity gate.
    assert adapt.validate("катлаулы","сүз сүз")[1] == 7


def test_negation_cannot_disappear_even_with_high_semantic_similarity(monkeypatch):
    before=analysis("Ул килмәде.",[token("килмәде",tags=["<neg>"],level=4)])
    after=analysis("Ул килде.",[token("килде",tags=[],level=1)])
    monkeypatch.setattr(adapt.analyze,"analyze_text_apertium",lambda t: before if t == before['text'] else after)
    monkeypatch.setattr(adapt,"semantic_similarity",lambda *_: .99)
    assert adapt.validate(before['text'],after['text'])[1] == 3


def test_only_exact_unchanged_context_can_be_removed_from_model_output():
    assert adapt._selection_output("Бу бик зур китап.","гаять","Бу гаять зур китап.",3) == "бик"
    assert adapt._selection_output("Бу бик зур йорт.","гаять","Бу гаять зур китап.",3) == "Бу бик зур йорт."
    # Repeated words require the exact selected offset; never assume the first occurrence.
    context="Гаять матур, гаять зур."
    assert adapt._context_pair("гаять","бик",context,context.index("гаять")) == (context,"Гаять матур, бик зур.")


def test_explicit_selected_word_receives_a_mapping_even_below_automatic_threshold(monkeypatch):
    from app import lexicon
    found=[]
    def mappings(pairs,**kwargs):
        found.extend(pairs)
        assert kwargs['synonyms_only']
        return {('нәни','adj'):{'simple_lemma':'кечкенә'}}
    monkeypatch.setattr(lexicon,'simplifications',mappings)
    _,user,forbidden,_named=adapt._prompt('нәни',analysis('нәни',[token('нәни',pos='adj',level=3)]),
        {'lexical_threshold':4,'max_sentence_words':14},'', 'Бу нәни бала.',selection=True)
    assert found == [('нәни','adj')]
    assert forbidden == {'нәни'} and 'нәни → кечкенә' in user
    assert '[…]' not in user


def test_a_long_paragraph_without_blank_lines_is_cut_into_blocks_the_model_can_answer():
    verse = "\n".join(f"Строка номер {i} в этой поэме, довольно длинная для теста." for i in range(20))
    text = f"Кыска абзац.\n\n{verse}"
    blocks = adapt._blocks(text)

    assert len(blocks) > 2, "a 20-line poem must not be sent to the model as one block"
    assert blocks[0].group() == "Кыска абзац."
    assert all(text[b.start():b.end()] == b.group() for b in blocks), "glosses are placed by page offsets"
    assert blocks[-1].end() == len(text), "the tail of the page must be adapted too"
    assert all(len(b.group()) <= adapt.BLOCK_CHARS + 80 for b in blocks)


@pytest.mark.parametrize("text", [
    "Кояш чыкты. Авылда кешеләр уянды. " * 80,
    "Бик озын җөмләдә күп сүзләр бар " * 80,
    "\t  " + "Озын юл. " * 80 + "\n" + "Икенче юл. " * 80 + "  ",
    "ө" * 1000,
])
def test_long_prose_blocks_have_bounded_size_and_preserve_every_source_span(text):
    blocks = adapt._blocks(text)
    assert len(blocks) > 1
    assert all(0 < len(block.group()) <= adapt.BLOCK_CHARS for block in blocks)
    cursor, restored = 0, []
    for block in blocks:
        assert block.start() >= cursor
        assert text[block.start():block.end()] == block.group()
        assert not text[cursor:block.start()].strip(), "only whitespace may stay outside model input"
        restored.extend((text[cursor:block.start()], block.group()))
        cursor = block.end()
    restored.append(text[cursor:])
    assert "".join(restored) == text


def test_concurrent_readers_reuse_one_validated_generation_and_its_id(database, monkeypatch):
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda value: analysis(value, []))
    with database() as conn:
        conn.execute("INSERT INTO users(id,login,pw_hash) VALUES(2,'second','test')")
    calls = []

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def rewrite(value, *args, **kwargs):
            calls.append(value)
            started.set()
            await release.wait()
            return {"text": "Китап матур.", "validated": True, "fail_stage": None,
                    "glosses": [], "morph_hints": []}

        monkeypatch.setattr(adapt, "adapt_text", rewrite)
        first = asyncio.create_task(adapt.adapt_page(1, 1, 1, {"level": 2}))
        await started.wait()
        second = asyncio.create_task(adapt.adapt_page(1, 1, 2, {"level": 2}))
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(first, second)
        assert len(calls) == 1
        assert [result["cached"] for result in results] == [False, True]
        assert results[0]["adaptation_id"] == results[1]["adaptation_id"]
        assert results[0]["text"] == results[1]["text"] == "Китап матур."
        with database() as conn:
            saved = conn.execute("SELECT id,validated FROM adaptations").fetchall()
            assert len(saved) == 1 and saved[0]["id"] == results[0]["adaptation_id"]
        assert not adapt._page_locks, "completed pages must not retain locks or event loops"

    asyncio.run(run())


def test_concurrent_fallback_is_reused_only_for_the_same_reader(database, monkeypatch):
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda value: analysis(value, []))
    with database() as conn:
        conn.execute("INSERT INTO users(id,login,pw_hash) VALUES(2,'second','test')")
    calls = []

    async def rewrite(value, *args, **kwargs):
        calls.append(value)
        await asyncio.sleep(0)
        return {"text": value, "validated": False, "fail_stage": 5,
                "glosses": [], "morph_hints": []}

    monkeypatch.setattr(adapt, "adapt_text", rewrite)

    async def run():
        results = await asyncio.gather(*(adapt.adapt_page(1, 1, user, {"level": 2}) for user in (1, 1, 2)))
        assert len(calls) == 2
        assert results[0]["adaptation_id"] == results[1]["adaptation_id"]
        assert results[2]["adaptation_id"] != results[0]["adaptation_id"]
        assert not any(result["validated"] for result in results)

    asyncio.run(run())


def test_cancelling_prefetch_does_not_cancel_or_deadlock_a_waiting_reader(database, monkeypatch):
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda value: analysis(value, []))

    async def run():
        started = asyncio.Event()
        calls = 0

        async def rewrite(value, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await asyncio.Event().wait()
            return {"text": "Китап матур.", "validated": True, "fail_stage": None,
                    "glosses": [], "morph_hints": []}

        monkeypatch.setattr(adapt, "adapt_text", rewrite)
        prefetch = asyncio.create_task(adapt.adapt_page(1, 1, 1, {"level": 2}))
        await started.wait()
        reader = asyncio.create_task(adapt.adapt_page(1, 1, 1, {"level": 2}))
        await asyncio.sleep(0)
        prefetch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await prefetch
        result = await asyncio.wait_for(reader, timeout=1)
        assert result["validated"] and result["adaptation_id"] > 0 and calls == 2

    asyncio.run(run())


@pytest.mark.parametrize("change", ["DELETE FROM pages", "UPDATE pages SET raw_text='Другое содержание.'"])
def test_page_changed_during_generation_cannot_receive_a_stale_adaptation(database, monkeypatch, change):
    monkeypatch.setattr(adapt.analyze, "analyze_text", lambda value: analysis(value, []))

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def rewrite(value, *args, **kwargs):
            started.set()
            await release.wait()
            return {"text": "Китап матур.", "validated": True, "fail_stage": None,
                    "glosses": [], "morph_hints": []}

        monkeypatch.setattr(adapt, "adapt_text", rewrite)
        task = asyncio.create_task(adapt.adapt_page(1, 1, 1, {"level": 2}))
        await started.wait()
        with database() as conn:
            conn.execute(change)
        release.set()
        with pytest.raises(ValueError, match="изменилась или была удалена"):
            await task
        with database() as conn:
            assert conn.execute("SELECT COUNT(*) FROM adaptations").fetchone()[0] == 0

    asyncio.run(run())


def test_the_model_answer_keeps_the_line_structure_of_the_page():
    assert adapt._fit_lines("Беренче.\n\nИкенче.\n\nӨченче.\n", "бер\nике\nөч") == "Беренче.\nИкенче.\nӨченче."
    assert adapt._fit_lines("Бер юл\nикегә бүленгән", "бер юл гына") == "Бер юл икегә бүленгән"
    assert adapt._fit_lines("Беренче.\n\nИкенче.", "бер\n\nике") == "Беренче.\n\nИкенче."


def test_the_answer_budget_grows_with_the_text():
    assert adapt._answer_tokens("кыска") == 512
    assert adapt._answer_tokens("x" * 1400) > 1000
    assert adapt._answer_tokens("x" * 100000) <= 4096


def test_a_repeated_indefinite_ber_is_not_a_changed_number():
    tokens = lambda *words: [token(w, pos="num", tags=["<num>"]) for w in words]
    assert adapt._numbers("бер авыл", tokens("бер")) == adapt._numbers("бер авыл бар, бер генә", tokens("бер", "бер"))
    assert adapt._numbers("ике", tokens("ике")) != adapt._numbers("өч", tokens("өч"))
    assert adapt._numbers("42 китап", [])[0] != adapt._numbers("43 китап", [])[0]


def _stub_provider(monkeypatch, answers):
    class Stub:
        offline = False

        def __init__(self):
            self.answers = list(answers)

        async def complete(self, system, user, **kwargs):
            return self.answers.pop(0) if self.answers else ""

    stub = Stub()
    monkeypatch.setattr(adapt, "get_provider", lambda: stub)
    return stub


def test_a_word_named_in_a_russian_comment_becomes_hard_even_when_only_inflected(monkeypatch):
    from app import lexicon

    monkeypatch.setattr(lexicon, "simplifications", lambda pairs, **kwargs: {})
    text = "Кояш балкый."
    before = analysis(text, [token("Кояш", lemma="кояш", pos="n", level=1, start=0, end=4),
                             token("балкый", lemma="балкы", pos="v", level=4, start=5, end=11)])
    # Threshold 5 keeps балкы below the automatic bar: only the comment can make it hard.
    controls = {"lexical_threshold": 5.0, "max_sentence_words": 14, "level": 2.0}

    _, user, forbidden, named = adapt._prompt(text, before, controls, "не понял слово балкый", "")

    assert named == {"балкы"}
    assert forbidden == {"балкы"}
    assert "HARD LEMMAS: балкы" in user
    assert "THE READER NAMED: балкый" in user


def test_a_proper_name_is_never_named_by_a_comment(monkeypatch):
    from app import lexicon

    monkeypatch.setattr(lexicon, "simplifications", lambda pairs, **kwargs: {})
    text = "Кырлай матур."
    before = analysis(text, [token("Кырлай", lemma="Кырлай", pos="np", level=4, start=0, end=6)])

    _, _, forbidden, named = adapt._prompt(text, before, {"lexical_threshold": 5.0, "max_sentence_words": 14,
                                                          "level": 2.0}, "не понял Кырлай", "")

    assert named == set() and forbidden == set()


def test_a_targeted_rewrite_is_accepted_when_the_named_word_is_gone(monkeypatch):
    before = analysis("Кояш балкый.", [token("балкый", lemma="балкы", pos="v", level=4)])
    after = analysis("Кояш яктыра.", [token("яктыра", lemma="яктыр", pos="v", level=6)])
    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", lambda t: before if "балкый" in t else after)
    monkeypatch.setattr(adapt, "_dictionary_candidate", lambda a, *_: None)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .95)
    args = ("Кояш балкый.", "Кояш яктыра.", {"балкы"}, None, 2.0)

    assert adapt.validate(*args)[1] == 7
    assert adapt.validate(*args, targeted={"балкы"})[:2] == (True, None)
    # An untouched answer now fails at stage 2, before the softened simplification bar.
    assert adapt.validate("Кояш балкый.", "Кояш балкый.", {"балкы"}, None, 2.0, targeted={"балкы"})[1] == 2


def test_comment_explanation_names_the_replacement_and_the_kept_word(database, monkeypatch):
    from app import lexicon

    monkeypatch.setattr(lexicon, "simplifications", lambda pairs, **kwargs: {})
    text = "Кояш балкый."
    before = analysis(text, [token("Кояш", lemma="кояш", pos="n", level=1, start=0, end=4),
                             token("балкый", lemma="балкы", pos="v", level=4, start=5, end=11)])
    after = analysis("Кояш яктыра.", [token("Кояш", lemma="кояш", pos="n", level=1, start=0, end=4),
                                      token("яктыра", lemma="яктыр", pos="v", level=3, start=5, end=11)])
    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", lambda t: before if "балкый" in t else after)
    monkeypatch.setattr(adapt, "_dictionary_candidate", lambda a, *_: None)
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .95)

    _stub_provider(monkeypatch, ["Кояш яктыра."])
    replaced = asyncio.run(adapt.adapt_text(text, {"level": 2}, comment="не понял слово балкый"))

    assert replaced["validated"] and replaced["text"] == "Кояш яктыра."
    assert replaced["comment_explanation"] == "Заменили «балкый» на «яктыра» — так проще."

    _stub_provider(monkeypatch, [text, text])
    kept = asyncio.run(adapt.adapt_text(text, {"level": 2}, comment="не понял слово балкый"))

    assert not kept["validated"]
    assert kept["comment_explanation"] == "Простого синонима для «балкый» нет; оставили слово и дали перевод."


def test_a_request_without_a_comment_carries_no_explanation(database, monkeypatch):
    from app import lexicon

    monkeypatch.setattr(lexicon, "simplifications", lambda pairs, **kwargs: {})
    text = "Кояш балкый."
    before = analysis(text, [token("балкый", lemma="балкы", pos="v", level=4, start=5, end=11)])
    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", lambda t: before)
    monkeypatch.setattr(adapt, "_dictionary_candidate", lambda a, *_: None)
    _stub_provider(monkeypatch, [""])

    assert "comment_explanation" not in asyncio.run(adapt.adapt_text(text, {"level": 2}))


def test_glosses_keep_one_per_lemma_and_drop_a_machine_verb_gloss_that_is_not_a_verb(database):
    with database() as conn:
        conn.execute("ALTER TABLE lexicon ADD COLUMN translation_source TEXT")
        conn.executemany("INSERT INTO lexicon(lemma,pos,level,translation_ru,translation_source) VALUES(?,?,?,?,?)", [
            ("алкышлаш", "v", 5, "аплодисменты", "yandex-mt"),
            ("авырай", "v", 4, "становиться тяжелым", "yandex-mt"),
            ("китапханә", "n", 3, "библиотека", None),
        ])
    tokens = [token("Китапханәгә", lemma="китапханә", level=3, start=0, end=11, translation_ru="библиотека"),
              token("Китапханәдә", lemma="китапханә", level=3, start=12, end=23, translation_ru="библиотека"),
              token("алкышлашты", lemma="алкышлаш", pos="v", level=5, start=24, end=34,
                    translation_ru="аплодисменты"),
              token("авырайды", lemma="авырай", pos="v", level=4, start=35, end=43,
                    translation_ru="становиться тяжелым")]

    glosses, _ = adapt._hints(analysis("x", tokens),
                              {"lexical_threshold": 2.0, "level": 2.0, "morph_hint_fraction": 0.0})

    assert [g["lemma"] for g in glosses] == ["китапханә", "авырай"]
    assert glosses[0]["surface"] == "Китапханәгә"


def test_the_dictionary_still_simplifies_when_the_model_is_unreachable(database, monkeypatch):
    """A dead proxy must not turn a page with sanctioned replacements into an untouched original."""
    text = "Кошлар сайрый."
    with database() as conn:
        conn.execute("UPDATE pages SET raw_text=?", (text,))
    before = analysis(text, [token("Кошлар", lemma="кош", level=1, end=6),
                             token("сайрый", lemma="сайра", pos="v", tags=["<iv>", "<prc_impf>"], level=4, start=7, end=13)])
    after = analysis("Кошлар җырлый.", [token("Кошлар", lemma="кош", level=1, end=6),
                                        token("җырлый", lemma="җырла", pos="v", tags=["<tv>", "<prc_impf>"], level=1, start=7, end=13)])
    monkeypatch.setattr(adapt.analyze, "analyze_text_apertium", lambda value: before if value == text else after)
    monkeypatch.setattr(adapt, "_dictionary_candidate", lambda *a, **k: "Кошлар җырлый.")
    monkeypatch.setattr(adapt, "semantic_similarity", lambda a, b: .95)

    class Dead:
        offline = True
        async def complete(self, *args, **kwargs):
            raise AssertionError("the model must not be called while it is offline")
    monkeypatch.setattr(adapt, "get_provider", lambda: Dead())

    result = asyncio.run(adapt.adapt_text(text, {"level": 1.0}))

    assert result["validated"] and result["text"] == "Кошлар җырлый." and result["engine"] == "dictionary"


def test_a_replacement_is_inflected_even_when_its_valency_differs(monkeypatch):
    """сайра is intransitive and җырла transitive; asking for җырла<iv> alone loses the replacement."""
    asked = []

    def generator(lemma, pos, tags, *, surface=""):
        asked.append(tuple(tags))
        return "җырлый" if "<iv>" not in tags else None
    monkeypatch.setattr(adapt.morph, "_generate_exact", generator, raising=False)

    from app import morph
    monkeypatch.setattr(morph, "_generate_exact", generator)
    assert morph.generate_form("җырла", "v", ["<iv>", "<prc_impf>"]) == "җырлый"
    assert ("<iv>", "<prc_impf>") in asked and any("<tv>" in tags for tags in asked)
