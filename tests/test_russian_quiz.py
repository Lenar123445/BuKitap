"""Russian presentation must retain private answers and Tatar source grounding."""

import asyncio
import copy
import json

import pytest

from app import quiz
from app.config import settings
from app.db import get_db, init_db
from app.demo import seed_demo


@pytest.fixture
def russian_question(monkeypatch):
    # The translation is grounded independently by the application's dictionary.
    monkeypatch.setattr(quiz, "embedding_vectors", lambda _: [
        [1., 0., 0., 0.], [0., 1., 0., 0.], [0., 0., 1., 0.], [0., 0., 0., 1.], [1., 0., 0., 0.]])
    return {
        "axis": "concrete", "prompt": "Что взяла Амина?", "correct_id": "a",
        "options": [{"id": key, "text": text} for key, text in zip("abcd", ["Книга", "Яблоко", "Дом", "Вода"])],
        "explanation": "Амина взяла книгу.", "evidence_quote": "Әминә китап алды.", "answer_quote": "китап",
    }


def page():
    return {"text": "Әминә китап алды. Ул укый.", "tokens": [
        {"surface": "китап", "lemma": "китап", "translation_ru": "книга", "unknown": False, "ambiguous": False}]}


def test_russian_answer_is_grounded_in_tatar_quote_and_dictionary(russian_question):
    result = quiz.validate_question(russian_question, page())
    assert result and result["correct_id"] == "a"
    assert "Әминә китап алды." in result["explanation"]
    assert {option["text"] for option in result["options"]} == {"Книга", "Яблоко", "Дом", "Вода"}
    assert "Книга" not in page()["text"]
    public = quiz.public_questions([{**result, "evidence_quote": "private", "answer_quote": "private"}])[0]
    assert set(public) == {"axis", "prompt", "options"}


@pytest.mark.parametrize("change", [
    {"evidence_quote": "Әминә алма алды."},  # Fabricated source sentence.
    {"answer_quote": "Ул"},  # In the page, but not the cited sentence.
    {"answer_quote": "кит"},  # A substring is not a complete source word.
    {"correct_id": "b"},  # Valid source quotation cannot justify the wrong translation.
    {"prompt": "Әминә нәрсә алды?"},
    {"explanation": "Әминә китап алды."},
    {"evidence_quote": ""},
])
def test_bad_evidence_wrong_answer_and_wrong_language_are_rejected(russian_question, change):
    candidate = {**russian_question, **change}
    assert quiz.validate_question(candidate, page()) is None


def test_opaque_or_duplicate_option_ids_are_not_accepted(russian_question):
    candidate = copy.deepcopy(russian_question)
    candidate["options"][-1]["id"] = "other"
    assert quiz.validate_question(candidate, page()) is None


def test_russian_gist_requires_source_support_and_a_distinct_correct_answer(russian_question, monkeypatch):
    candidate = {**russian_question, "axis": "gist", "answer_quote": "", "prompt": "О чём этот отрывок?"}
    assert quiz.validate_question(candidate, page()) is not None
    monkeypatch.setattr(quiz, "embedding_vectors", lambda _: [
        [1., 0., 0., 0.], [0., 1., 0., 0.], [0., 0., 1., 0.], [0., 0., 0., 1.], [.1, .9, 0., 0.]])
    assert quiz.validate_question(candidate, page()) is None


def test_missing_embeddings_leave_only_trusted_fixture_and_grammar_questions(russian_question, monkeypatch):
    monkeypatch.setattr(quiz, "embedding_vectors", lambda _: None)
    assert quiz.validate_question(russian_question, page()) is None


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "quiz.db")
    init_db()
    seed_demo()


def test_fixture_migration_keeps_answer_history_and_old_model_questions(seeded):
    with get_db() as conn:
        before = [dict(row) for row in conn.execute("SELECT * FROM quiz_questions ORDER BY id")]
        first = before[0]
        conn.execute("DELETE FROM app_meta WHERE key='demo_russian_v2'")
        conn.execute("UPDATE quiz_questions SET language='tt',prompt='Иске сорау'")
        conn.execute("INSERT INTO users(id,login,pw_hash) VALUES(1,'migration-reader','unused')")
        conn.execute("INSERT INTO reading_sessions(id,user_id,doc_id) VALUES(1,1,?)", (first["doc_id"],))
        conn.execute("""INSERT INTO quiz_answers(question_id,user_id,session_id,chosen_id,is_correct)
            VALUES(?,1,1,?,1)""", (first["id"], first["correct_id"]))
        old_id = conn.execute("""INSERT INTO quiz_questions(doc_id,page_no,axis,prompt,options,correct_id,generated_by,language)
            VALUES(1,1,'grammar','Иске сорау','[]','a','rules','tt')""").lastrowid
    seed_demo()
    with get_db() as conn:
        after = [dict(row) for row in conn.execute("SELECT * FROM quiz_questions WHERE generated_by='fixture' ORDER BY id")]
        assert [row["id"] for row in after] == [row["id"] for row in before]
        assert [row["correct_id"] for row in after] == [row["correct_id"] for row in before]
        assert all(row["language"] == "ru" and row["prompt"] != "Иске сорау" for row in after)
        answer = dict(conn.execute("SELECT * FROM quiz_answers").fetchone())
        assert answer["question_id"] == first["id"] and answer["is_correct"] == 1
        assert conn.execute("SELECT language FROM quiz_questions WHERE id=?", (old_id,)).fetchone()[0] == "tt"
    assert old_id not in {question["id"] for question in quiz.load_questions(1, 1)}


def test_seed_does_not_override_admin_moderation_on_restart(seeded):
    with get_db() as conn:
        conn.execute("UPDATE documents SET content_rating='unreviewed' WHERE id=1")
    seed_demo()
    with get_db() as conn:
        assert conn.execute("SELECT content_rating FROM documents WHERE id=1").fetchone()[0] == "unreviewed"


def test_modified_demo_is_not_automatically_marked_safe_during_migration(seeded):
    with get_db() as conn:
        conn.execute("DELETE FROM app_meta WHERE key='demo_russian_v2'")
        conn.execute("UPDATE documents SET content_rating='unreviewed' WHERE id=1")
        conn.execute("UPDATE pages SET raw_text='Changed by operator' WHERE doc_id=1 AND page_no=1")
    seed_demo()
    with get_db() as conn:
        assert conn.execute("SELECT content_rating FROM documents WHERE id=1").fetchone()[0] == "unreviewed"


def test_bundled_comprehension_questions_are_russian(seeded):
    with get_db() as conn:
        questions = conn.execute("SELECT prompt,options,language FROM quiz_questions WHERE generated_by='fixture'").fetchall()
    assert len(questions) == 14
    for question in questions:
        assert question["language"] == "ru" and quiz._russian_text(question["prompt"])
        assert all(quiz._russian_text(option["text"]) for option in json.loads(question["options"]))


def test_a_quote_copied_with_a_space_where_the_page_breaks_the_line_is_still_verbatim():
    source = "Ул авылның, — һич онытмыйм, — һәр ягы урман иде,\nУл болын, яшел үләннәр хәтфәдән юрган иде."
    assert quiz._source_spans("һәр ягы урман иде, Ул болын, яшел", source)
    assert quiz._source_spans("урман  иде,   Ул", source)
    assert not quiz._source_spans("һәр ягы болын иде", source)
    assert not quiz._source_spans("рман иде", source)  # a word tail is not a quote
    assert quiz._source_spans("Ул авылның, - һич онытмыйм, - һәр ягы", source)  # a hyphen typed for the dash
    assert not quiz._source_spans("   ", source)


def test_rejection_reasons_name_the_language_and_quote_problems(russian_question):
    tatar = {**russian_question, "prompt": "Әминә нәрсә алды?"}
    question, reason = quiz._check_question(tatar, page())
    assert question is None and "Russian" in reason

    pasted = {**russian_question, "evidence_quote": "Әминә алма алды."}
    assert "verbatim" in quiz._check_question(pasted, page())[1]
    assert quiz._check_question(russian_question, page())[1] is None


def test_generation_retries_once_and_tells_the_model_why(seeded, monkeypatch):
    with get_db() as conn:
        conn.execute("DELETE FROM quiz_questions WHERE doc_id=1 AND page_no=1")
        text = conn.execute("SELECT raw_text FROM pages WHERE doc_id=1 AND page_no=1").fetchone()[0]
    sentence = text.split(".")[0].strip() + "."
    monkeypatch.setattr(quiz, "embedding_vectors", lambda items: [
        [1., 0., 0., 0.], [0., 1., 0., 0.], [0., 0., 1., 0.], [0., 0., 0., 1.], [1., 0., 0., 0.]])
    calls = []

    def gist(prompt_text):
        return json.dumps({"questions": [{
            "axis": "gist", "prompt": prompt_text, "correct_id": "a", "answer_quote": "", "evidence_quote": sentence,
            "options": [{"id": key, "text": value} for key, value in zip("abcd", ["Про книгу", "Про море", "Про город", "Про сон"])],
            "explanation": "Отрывок рассказывает о книге."}]}, ensure_ascii=False)

    class Provider:
        offline = False
        async def complete(self, system, user, **kwargs):
            calls.append(system)
            return gist("Бу өзек нәрсә турында?" if len(calls) == 1 else "О чём этот отрывок?")
    monkeypatch.setattr(quiz, "get_provider", lambda: Provider())

    questions = asyncio.run(quiz.ensure_questions(1, 1))

    assert len(calls) == 2 and "The previous attempt was rejected" in calls[1] and "The previous attempt" not in calls[0]
    assert "must be in Russian" in calls[1]
    stored = [q for q in questions if q["axis"] == "gist"]
    assert len(stored) == 1 and stored[0]["generated_by"] == "llm" and stored[0]["prompt"] == "О чём этот отрывок?"


def test_questions_are_dropped_when_the_page_text_changed_while_the_model_was_running(seeded, monkeypatch):
    """scripts/repaginate.py renumbers pages; an in-flight generation must not attach its questions
    to whatever text now sits at that page number, because a stored axis is never regenerated."""
    with get_db() as conn:
        conn.execute("DELETE FROM quiz_questions WHERE doc_id=1 AND page_no=1")
        text = conn.execute("SELECT raw_text FROM pages WHERE doc_id=1 AND page_no=1").fetchone()[0]
    sentence = text.split(".")[0].strip() + "."
    monkeypatch.setattr(quiz, "embedding_vectors", lambda items: [
        [1., 0., 0., 0.], [0., 1., 0., 0.], [0., 0., 1., 0.], [0., 0., 0., 1.], [1., 0., 0., 0.]])

    class Provider:
        offline = False

        async def complete(self, system, user, **kwargs):
            # The page is re-split under the running generation, exactly as --apply does:
            # the old questions go and this page number comes to hold different text.
            with get_db() as conn:
                conn.execute("DELETE FROM quiz_questions WHERE doc_id=1")
                conn.execute("UPDATE pages SET raw_text='Башка бит.' WHERE doc_id=1 AND page_no=1")
            return json.dumps({"questions": [{
                "axis": "gist", "prompt": "О чём этот отрывок?", "correct_id": "a", "answer_quote": "",
                "evidence_quote": sentence, "explanation": "Отрывок рассказывает о книге.",
                "options": [{"id": key, "text": value}
                            for key, value in zip("abcd", ["Про книгу", "Про море", "Про город", "Про сон"])]}]},
                ensure_ascii=False)

    monkeypatch.setattr(quiz, "get_provider", lambda: Provider())

    assert asyncio.run(quiz.ensure_questions(1, 1)) == []
    assert quiz.load_questions(1, 1) == []
