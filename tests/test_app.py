import json
import re

from fastapi.testclient import TestClient
import pytest

from app.config import settings
from app.db import get_db
from app.main import app


@pytest.fixture
def client(tmp_path,monkeypatch):
    monkeypatch.setattr(settings,"db_path",tmp_path / "test.db")
    monkeypatch.setattr(settings,"llm_provider","mock")
    with TestClient(app) as client:
        yield client


@pytest.fixture
def cloud_client(tmp_path,monkeypatch):
    import httpx
    from app.llm import factory
    monkeypatch.setattr(settings,"db_path",tmp_path / "test.db")
    monkeypatch.setattr(settings,"llm_provider","mock")
    monkeypatch.setattr(settings,"ai_token_active",True)
    monkeypatch.setattr(settings,"ai_api_token","test-secret-token")
    transport=httpx.MockTransport(lambda request: httpx.Response(200,json={"data":[]}))
    build=factory.CloudProvider
    monkeypatch.setattr(factory,"CloudProvider",
                        lambda *args,**kwargs: build(*args,**{**kwargs,"transport":transport}))
    factory._provider=None
    factory._provider_key=None
    with TestClient(app) as client:
        yield client


def test_the_cloud_token_reaches_neither_the_status_endpoint_nor_a_rendered_page(cloud_client):
    status=cloud_client.get("/api/status").json()
    assert status["configured_provider"]=="cloud" and status["external"] is True
    assert status["offline"] is False and status["model"]==settings.ai_model
    assert "test-secret-token" not in json.dumps(status)
    library,reader=cloud_client.get("/").text,cloud_client.get("/read/1").text
    assert "test-secret-token" not in library and "test-secret-token" not in reader
    assert "Внешняя модель" in library and "is-external" in library


def test_a_disabled_toggle_keeps_the_offline_contract_unchanged(client):
    status=client.get("/api/status").json()
    assert status["provider"]=="mock" and status["configured_provider"]=="mock"
    assert status["offline"] is True and status["external"] is False
    assert "Внешняя модель" not in client.get("/").text


def test_three_help_requests_on_a_page_lower_its_hints_and_nudge_the_vocabulary_rate(client):
    from app.scoring import HELP_THRESHOLD
    page=client.get("/api/pages/1/1").json()
    before=page["knobs"]["level"]
    paragraph=page["analysis"]["paragraphs"][0]
    token=next(t for t in paragraph["tokens"] if not t.get("unknown"))
    body={"doc_id":1,"page_no":1,"action":"morph","selection":{"start":token["start"],"end":token["end"],"text":token["surface"]},
          "sentence":paragraph["text"],"paragraph":paragraph["text"]}
    headers=csrf(client)
    counts=[client.post("/api/selection",headers=headers,json=body).json()["page_help"] for _ in range(HELP_THRESHOLD)]
    assert counts==list(range(1,HELP_THRESHOLD+1))
    after=client.get("/api/pages/1/1").json()
    assert after["knobs"]["page_help"]==HELP_THRESHOLD and after["knobs"]["level"]==before-1
    assert after["state"]["rate_concrete"]<page["state"]["rate_concrete"] and after["state"]["attempts_concrete"]==page["state"]["attempts_concrete"]
    # Another page of the same book starts calm again.
    assert client.get("/api/pages/1/2").json()["knobs"]["page_help"]==0
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM help_events").fetchone()[0]==HELP_THRESHOLD


def test_page_button_counts_once_per_page_but_a_second_page_counts_again(client):
    headers=csrf(client)
    for _ in range(2):
        assert client.post("/api/pages/1/1/adapt",headers=headers).status_code==200
    assert client.get("/api/pages/1/1").json()["knobs"]["page_help"]==1
    assert client.post("/api/pages/1/2/adapt",headers=headers).status_code==200
    with get_db() as conn:
        rows=conn.execute("SELECT page_no,action FROM help_events ORDER BY page_no").fetchall()
    assert [tuple(row) for row in rows]==[(1,"page_simplify"),(2,"page_simplify")]


def test_page_button_and_word_requests_share_the_help_threshold(client):
    from app.scoring import HELP_THRESHOLD
    page=client.get("/api/pages/1/1").json()
    before=page["knobs"]["level"]
    paragraph=page["analysis"]["paragraphs"][0]
    token=next(t for t in paragraph["tokens"] if not t.get("unknown"))
    body={"doc_id":1,"page_no":1,"action":"morph","selection":{"start":token["start"],"end":token["end"],"text":token["surface"]},
          "sentence":paragraph["text"],"paragraph":paragraph["text"]}
    headers=csrf(client)
    client.post("/api/pages/1/1/adapt",headers=headers)
    for _ in range(HELP_THRESHOLD-1):
        client.post("/api/selection",headers=headers,json=body)
    after=client.get("/api/pages/1/1").json()
    assert after["knobs"]["page_help"]==HELP_THRESHOLD and after["knobs"]["level"]==before-1


def csrf(client,path="/"):
    html=client.get(path).text
    match=re.search(r'name="csrf-token" content="([^"]+)"',html)
    assert match,html[:500]
    return {"X-CSRF-Token":match[1]}


def test_library_guest_reading_and_precomputed_questions(client):
    assert "KITAPBU" in client.get("/").text
    assert client.get("/read/1").status_code==200
    data=client.get("/api/pages/1/1").json()
    assert len(data["analysis"]["paragraphs"])==2
    questions=client.get("/api/quiz/1/1").json()["questions"]
    assert {q["axis"] for q in questions}=={"concrete","gist","grammar"}
    assert all("correct_id" not in q and "explanation" not in q for q in questions)


def test_reader_visit_schedules_lookahead_and_quiz_api_returns_without_waiting(client, monkeypatch):
    from app import quiz_jobs
    import asyncio
    calls = []
    async def slow_questions(doc_id, page_no):
        calls.append((doc_id, page_no))
        await asyncio.Event().wait()
    monkeypatch.setattr(quiz_jobs, 'ensure_questions', slow_questions)
    headers = csrf(client, '/read/1')
    uploaded = client.post('/api/documents', headers=headers, data={
        'title':'Prefetch test', 'text':'Китаплар матур.\fБалалар укый.\fБакча матур.\fЯңа китап.'})
    doc_id = uploaded.json()['doc_id']
    page = client.get(f'/api/pages/{doc_id}/1').json()
    assert page['quiz_status'] == 'preparing'
    jobs = client.app.state.quiz_jobs
    assert jobs.pending == {(doc_id,1),(doc_id,2),(doc_id,3)}
    response = client.get(f'/api/quiz/{doc_id}/1').json()
    assert response == {'questions':[], 'status':'preparing'}
    assert calls == [(doc_id,1)]
    client.cookies.clear()
    assert client.get(f'/api/quiz/{doc_id}/1').status_code == 404


def test_csrf_and_registration_preserves_guest_progress(client):
    client.get("/read/1")
    assert client.post("/api/sessions",json={"doc_id":1}).status_code==403
    headers=csrf(client)
    with get_db() as db:
        before=dict(db.execute("SELECT * FROM reading_sessions").fetchone())
    result=client.post("/auth/register",data={"csrf_token":headers["X-CSRF-Token"],"login":"reader","password":"long-pass123","birth_year":"1990"})
    assert result.status_code==200
    with get_db() as db:
        user=dict(db.execute("SELECT * FROM users WHERE login='reader'").fetchone())
        assert user["id"]==before["user_id"] and not user["is_guest"]
        assert "long-pass123" not in user["pw_hash"]
    headers=csrf(client)
    client.post("/auth/logout",data={"csrf_token":headers["X-CSRF-Token"]})
    headers=csrf(client,"/login")
    assert client.post("/auth/login",data={"csrf_token":headers["X-CSRF-Token"],"login":"reader","password":"wrong"}).status_code==400
    assert client.post("/auth/login",data={"csrf_token":headers["X-CSRF-Token"],"login":"reader","password":"long-pass123"}).status_code==200


def test_answer_transaction_is_idempotent_and_axes_independent(client):
    headers=csrf(client,"/read/1")
    with get_db() as db:
        question=dict(db.execute("SELECT * FROM quiz_questions WHERE doc_id=1 AND page_no=1 AND axis='grammar'").fetchone())
    payload={"question_id":question["id"],"chosen_id":question["correct_id"]}
    first=client.post("/api/quiz/answer",headers=headers,json=payload)
    assert first.status_code==200,first.text
    data=first.json()
    assert data["state"]["rate_grammar"]==pytest.approx(.65)
    assert data["state"]["rate_concrete"]==.5
    second=client.post("/api/quiz/answer",headers=headers,json=payload).json()
    assert second["already_answered"]
    assert second["state"]["attempts_grammar"]==1
    assert client.post("/api/quiz/answer",headers=headers,json={**payload,"chosen_id":"invalid"}).status_code==422
    assert client.get("/api/pages/1/2").json()["knobs"]["w_morph"]==pytest.approx(.35)


def test_isolated_session_and_explicit_restart(client):
    headers=csrf(client)
    state=client.post("/api/sessions",headers=headers,json={"doc_id":1,"isolated":True,"restart":True}).json()
    assert state["isolated"]==1
    with get_db() as db:
        question=dict(db.execute("SELECT * FROM quiz_questions WHERE doc_id=1 LIMIT 1").fetchone())
    response=client.post("/api/quiz/answer",headers=headers,json={"question_id":question["id"],"chosen_id":question["correct_id"]})
    assert response.json()["state"]["attempts_concrete"]==1
    with get_db() as db:
        global_state=dict(db.execute("SELECT * FROM user_state").fetchone())
        assert global_state["attempts_concrete"]==0 and global_state["rate_concrete"]==.5
    restarted=client.post("/api/sessions",headers=headers,json={"doc_id":1,"isolated":True,"restart":True}).json()
    assert restarted["attempts_concrete"]==0
    with get_db() as db:
        assert db.execute("SELECT COUNT(*) FROM quiz_answers").fetchone()[0]==0


def test_selection_translation_morph_and_targeted_gloss(client):
    headers=csrf(client,"/read/1")
    page=client.get("/api/pages/1/1").json()["analysis"]["paragraphs"][0]
    text="Китапханәдә"
    start=page["text"].index(text)
    payload={"doc_id":1,"page_no":1,"action":"translate","selection":{"start":start,"end":start+len(text),"text":text},
             "sentence":"Китапханәдә китаплар күп.","paragraph":page["text"]}
    translated=client.post("/api/selection",headers=headers,json=payload)
    assert translated.status_code==200,translated.text
    assert translated.json()["word"]["translation"]=="библиотека"
    assert translated.json()["sentence_ru"]=="В библиотеке много книг."
    morphology=client.post("/api/selection",headers=headers,json={**payload,"action":"morph"}).json()
    assert morphology["tokens"][0]["breakdown"]
    automatic=client.post("/api/selection",headers=headers,json={**payload,"action":"simplify"}).json()
    targeted=client.post("/api/selection",headers=headers,json={**payload,"action":"comment","comment":"Не понял падеж"}).json()
    assert targeted["text"]==text and not targeted["validated"]
    assert targeted["knobs"]["w_lex"]==automatic["knobs"]["w_lex"] / 2
    invalid={**payload,"selection":{"start":start+1,"end":start+len(text),"text":text}}
    assert client.post("/api/selection",headers=headers,json=invalid).status_code==422


def test_private_upload_not_accessible_to_another_user(client):
    headers=csrf(client)
    result=client.post("/api/documents",headers=headers,files={"files":("story.txt","Китаплар матур.\fБалалар укый.","text/plain")},data={"title":"Минем китабым"})
    assert result.status_code==200,result.text
    doc_id=result.json()["doc_id"]
    assert result.json()["page_count"]==2
    assert client.get(f"/api/pages/{doc_id}/1").status_code==200
    client.cookies.clear()
    assert client.get(f"/read/{doc_id}").status_code==404
    assert client.get(f"/api/quiz/{doc_id}/1").status_code==404
    assert client.get(f"/api/pages/{doc_id}/1").status_code==404


def saved_adaptation(doc_id=1, page_no=1, *, text="📚 Балалар китап укый.\n\nКитап матур.",
                     validated=True, scope="page", original=None):
    with get_db() as conn:
        if original is None:
            original = conn.execute("SELECT raw_text FROM pages WHERE doc_id=? AND page_no=?",
                                    (doc_id,page_no)).fetchone()[0]
        return conn.execute(
            "INSERT INTO adaptations(doc_id,page_no,user_id,scope,result,validated) VALUES(?,?,?,?,?,?)",
            (doc_id,page_no,999,scope,json.dumps({"original":original,"text":text}),int(validated)),
        ).lastrowid


def adapted_selection(adaptation_id, *, text="китап", start=10):
    return {"doc_id":1,"page_no":1,"action":"translate","adaptation_id":adaptation_id,
            "selection":{"start":start,"end":start+len(text),"text":text},
            "sentence":"untrusted sentence","paragraph":"untrusted paragraph"}


def test_adapted_selection_uses_saved_rewrite_and_server_context(client, monkeypatch):
    from app import translate, adapt
    headers = csrf(client)
    adaptation_id = saved_adaptation()
    calls = []
    async def translation(text, sentence):
        calls.append((text,sentence))
        return {"translation":"книга"}
    monkeypatch.setattr(translate,"selection_translation",translation)
    response = client.post("/api/selection",headers=headers,json=adapted_selection(adaptation_id))
    assert response.status_code == 200, response.text
    assert calls == [("китап","📚 Балалар китап укый.")]
    assert response.json()["translation"] == "книга"
    async def simplify(text, state, **kwargs):
        assert text == "китап"
        assert kwargs["context"] == "📚 Балалар китап укый."
        assert kwargs["context_start"] == 10
        return {"text":text,"validated":False}
    monkeypatch.setattr(adapt,"adapt_text",simplify)
    response = client.post("/api/selection",headers=headers,
                           json={**adapted_selection(adaptation_id),"action":"simplify"})
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("saved", [
    {"validated":False}, {"scope":"selection"}, {"page_no":2},
    {"doc_id":2}, {"original":"old page"},
])
def test_selection_rejects_wrong_or_stale_adaptation(client, saved):
    headers = csrf(client)
    response = client.post("/api/selection",headers=headers,
                           json=adapted_selection(saved_adaptation(**saved)))
    assert response.status_code == 422
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM help_events").fetchone()[0] == 0


def test_adapted_selection_rejects_forged_offsets_and_cross_paragraph_ranges(client):
    headers = csrf(client)
    adaptation_id = saved_adaptation()
    for payload in (adapted_selection(adaptation_id,start=11),
                    adapted_selection(adaptation_id,text="forged"),
                    adapted_selection(adaptation_id,text="укый.\n\nКитап",start=16)):
        assert client.post("/api/selection",headers=headers,json=payload).status_code == 422


def test_adapted_selection_preserves_private_document_access(client):
    headers = csrf(client)
    uploaded = client.post("/api/documents",headers=headers,data={"text":"Китап матур."}).json()
    doc_id = uploaded["doc_id"]
    adaptation_id = saved_adaptation(doc_id=doc_id)
    client.cookies.clear()
    headers = csrf(client)
    response = client.post("/api/selection",headers=headers,
                           json={**adapted_selection(adaptation_id),"doc_id":doc_id})
    assert response.status_code == 404


def test_upload_character_limit_applies_to_all_files_together(client):
    headers = csrf(client)
    content = ("Китап " * 27000).encode()
    response = client.post("/api/documents",headers=headers,files=[
        ("files",("first.txt",content,"text/plain")),
        ("files",("second.txt",content,"text/plain")),
    ])
    assert response.status_code == 422
    assert "300 000" in response.json()["detail"]
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM documents WHERE is_demo=0").fetchone()[0] == 0


def test_resuming_session_does_not_wait_for_unrelated_database_writer(client):
    from concurrent.futures import ThreadPoolExecutor
    from app.main import get_session
    state = client.get("/api/pages/1/1").json()["state"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            resumed = pool.submit(get_session,state["user_id"],1)
            try:
                assert resumed.result(timeout=2)["id"] == state["id"]
            finally:
                conn.rollback()


def test_concurrent_page_help_counts_once_and_crosses_threshold_once(client):
    from concurrent.futures import ThreadPoolExecutor
    from app.main import with_page_help
    state = client.get("/api/pages/1/1").json()["state"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: with_page_help(state,1,"page_simplify"), range(12)))
        assert {result["page_help"] for result in results} == {1}
        results = list(pool.map(lambda _: with_page_help(state,1,"morph"), range(12)))
        assert sum(result["hints_lowered"] for result in results) == 1
    with get_db() as conn:
        current = conn.execute("SELECT * FROM reading_sessions WHERE id=?",(state["id"],)).fetchone()
        assert current["rate_concrete"] == pytest.approx(.35)
        assert current["level"] == pytest.approx(1.85)
        assert conn.execute("SELECT COUNT(*) FROM help_events").fetchone()[0] == 13


def test_bad_uploads_and_missing_pages_are_friendly(client):
    headers=csrf(client)
    result=client.post("/api/documents",headers=headers,files={"files":("broken.pdf",b"not a pdf","application/pdf")})
    assert result.status_code==422 and "detail" in result.json()
    assert client.post("/api/documents",headers=headers,data={"text":""}).status_code==422
    response=client.get("/read/1?page=999")
    assert response.status_code==404
    assert "Traceback" not in response.text


def test_global_reset_records_event_and_preserves_isolated_session(client):
    headers=csrf(client,"/read/1")
    client.post("/api/sessions",headers=headers,json={"doc_id":2,"isolated":True,"restart":True})
    with get_db() as db:
        db.execute("UPDATE user_state SET rate_gist=.9,attempts_gist=10")
        db.execute("UPDATE reading_sessions SET rate_gist=.8 WHERE isolated=1")
    result=client.post("/profile/reset",data={"csrf_token":headers["X-CSRF-Token"]})
    assert result.status_code==200
    with get_db() as db:
        assert db.execute("SELECT rate_gist FROM user_state").fetchone()[0]==.5
        assert db.execute("SELECT rate_gist FROM reading_sessions WHERE isolated=1").fetchone()[0]==.8
        assert db.execute("SELECT event FROM progress_events").fetchone()[0]=="reset_global"


def test_explicit_mode_change_exits_isolation_but_implicit_resume_preserves_it(client):
    headers=csrf(client)
    client.post('/api/sessions',headers=headers,json={'doc_id':1,'isolated':True})
    assert client.get('/api/pages/1/1').json()['state']['isolated']==1
    changed=client.post('/api/sessions',headers=headers,json={'doc_id':1,'isolated':False}).json()
    assert changed['isolated']==0


def test_chunked_body_limit_and_unicode_csrf_are_controlled_errors(client):
    csrf(client)
    response=client.post('/api/sessions',content=iter([b'x'*140000,b'x'*140000]),headers={'content-type':'application/json'})
    assert response.status_code==413
    response=client.post('/auth/logout',data={'csrf_token':'неверный'})
    assert response.status_code==403


def test_streaming_adaptation_returns_a_valid_final_payload(client):
    headers=csrf(client,'/read/1')
    response=client.post('/api/pages/1/1/adapt/stream',headers=headers)
    assert response.status_code==200
    events=[json.loads(line) for line in response.text.splitlines()]
    assert events[0]['type']=='progress'
    assert events[-1]['type']=='result'
    result=events[-1]['result']
    assert result['text']==result['original'] and result['mode']=='gloss'
    assert result['glosses'] or result['morph_hints']
