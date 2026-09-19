import re

import pytest
from fastapi.testclient import TestClient

from app.account_routes import PLACEMENT
from app.config import settings
from app.db import get_db
from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "accounts.db")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    monkeypatch.setattr(settings, "embeddings_enabled", False)
    with TestClient(app) as client:
        yield client


def token(client, path="/"):
    response = client.get(path)
    assert response.status_code == 200
    return re.search(r'name="csrf-token" content="([^"]+)"', response.text)[1]


def register(client, **data):
    return client.post("/auth/register", data={"csrf_token": token(client), "login": "account-reader",
                       "password": "test-password123", "placement_mode": "manual", "level": "A2", **data},
                       follow_redirects=False)


def make_admin(client):
    register(client)
    with get_db() as conn:
        conn.execute("UPDATE users SET is_admin=1 WHERE login='account-reader'")
        return conn.execute("SELECT id FROM users WHERE login='account-reader'").fetchone()[0]


def test_registration_applies_known_level_without_privilege_escalation(client):
    client.get("/read/1")
    response = register(client, level="B2", audience="seniors", is_admin="1")
    assert response.status_code == 303 and response.headers["location"] == "/"
    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE login='account-reader'").fetchone()
        assert user["placement_completed"] == 1 and user["audience"] == "seniors" and user["is_admin"] == 0
        assert conn.execute("SELECT level FROM user_state WHERE user_id=?", (user["id"],)).fetchone()[0] == 4
        assert conn.execute("SELECT level FROM reading_sessions WHERE user_id=?", (user["id"],)).fetchone()[0] == 4
    assert client.get("/admin").status_code == 403


def test_unknown_level_registration_uses_server_graded_test(client):
    response = register(client, placement_mode="test")
    assert response.status_code == 303 and response.headers["location"] == "/placement"
    csrf = token(client, "/placement")
    data = {question[0]: "unknown" for question in PLACEMENT}
    result = client.post("/placement", data={"csrf_token": csrf, **data, "level": "C2", "score": "10"})
    assert result.status_code == 200
    with get_db() as conn:
        assert conn.execute("SELECT level FROM user_state").fetchone()[0] == 1
        assert conn.execute("SELECT placement_completed FROM users").fetchone()[0] == 1
    correct = {question[0]: str(question[3]) for question in PLACEMENT}
    assert client.post("/placement", data={"csrf_token": csrf, **correct}).status_code == 200
    with get_db() as conn:
        assert conn.execute("SELECT level FROM user_state").fetchone()[0] == 5
    assert client.post("/placement", data={"csrf_token": csrf}).status_code == 422
    assert client.post("/placement", data=correct).status_code == 403


def test_profile_level_updates_ordinary_session_only_and_checks_input(client):
    register(client)
    client.get("/read/1")
    csrf = token(client, "/profile")
    assert client.post("/api/sessions", headers={"X-CSRF-Token": csrf}, json={"doc_id": 2, "isolated": True}).status_code == 200
    with get_db() as conn:
        conn.execute("UPDATE user_state SET attempts_concrete=7,rate_concrete=.8")
    response = client.post("/profile/level", data={"csrf_token": csrf, "level": "C1"})
    assert response.status_code == 200 and "Уровень обновлён" in response.text
    with get_db() as conn:
        state = conn.execute("SELECT * FROM user_state").fetchone()
        assert state["level"] == 5 and state["attempts_concrete"] == 7 and state["rate_concrete"] == .8
        assert conn.execute("SELECT level FROM reading_sessions WHERE isolated=0").fetchone()[0] == 5
        assert conn.execute("SELECT level FROM reading_sessions WHERE isolated=1").fetchone()[0] == 2
    for invalid in ("99", "nan", "A0", ""):
        assert client.post("/profile/level", data={"csrf_token": csrf, "level": invalid}).status_code == 422
    assert client.post("/profile/level", data={"level": "A1"}).status_code == 403


def test_profile_audience_persists_and_invalid_group_is_rejected(client):
    register(client)
    csrf = token(client, "/profile")
    assert client.post("/profile/audience", data={"csrf_token": csrf, "audience": "children"}).status_code == 200
    with get_db() as conn:
        assert conn.execute("SELECT audience FROM users").fetchone()[0] == "children"
    assert client.post("/profile/audience", data={"csrf_token": csrf, "audience": "admin"}).status_code == 422


def test_admin_denies_guests_and_non_admins_on_every_mutation(client):
    csrf = token(client, "/profile")
    assert client.get("/admin").status_code == 403
    assert client.get("/admin/documents/1").status_code == 403
    register(client)
    csrf = token(client)
    for url in ("/admin/documents/1/moderation", "/admin/users/1/role", "/admin/lexicon"):
        assert client.post(url, data={"csrf_token": csrf}).status_code == 403


def test_admin_moderation_role_changes_are_csrf_protected_and_audited(client):
    user_id = make_admin(client)
    page = client.get("/admin")
    assert page.status_code == 200 and "Администрирование" in page.text
    assert "pw_hash" not in page.text and "test-password123" not in page.text
    csrf = token(client, "/admin")
    assert client.post("/admin/documents/1/moderation", data={"audience": "children", "content_rating": "safe"}).status_code == 403
    result = client.post("/admin/documents/1/moderation", data={"csrf_token": csrf, "audience": "children", "content_rating": "safe"})
    assert result.status_code == 200
    with get_db() as conn:
        document = conn.execute("SELECT audience,content_rating FROM documents WHERE id=1").fetchone()
        assert tuple(document) == ("children", "safe")
        assert conn.execute("SELECT COUNT(*) FROM admin_events WHERE action='document_moderation'").fetchone()[0] == 1
    assert client.post(f"/admin/users/{user_id}/role", data={"csrf_token": csrf, "is_admin": "0"}).status_code == 409
    assert client.get("/admin/documents/1").status_code == 200
    assert client.get("/admin/documents/1?page=999").status_code == 404


def test_admin_can_review_levels_and_only_link_simpler_same_pos_words(client):
    make_admin(client)
    csrf = token(client, "/admin")
    with get_db() as conn:
        conn.execute("INSERT INTO lexicon(lemma,pos,level,source) VALUES('катлаулысынау','n',5,'test')")
        simple_id = conn.execute("INSERT INTO simple_words(lemma,pos,level) VALUES('гадисынау','n',1)").lastrowid
        bad_id = conn.execute("INSERT INTO simple_words(lemma,pos,level) VALUES('ялгышсынау','v',1)").lastrowid
    data = {"csrf_token": csrf, "lemma": "катлаулысынау", "pos": "n", "level": "C1",
            "simple_word_id": str(simple_id), "mapping_status": "approved", "mapping_relation": "synonym"}
    assert client.post("/admin/lexicon", data=data).status_code == 200
    with get_db() as conn:
        word = conn.execute("SELECT * FROM lexicon WHERE lemma='катлаулысынау'").fetchone()
        assert word["simple_word_id"] == simple_id and word["mapping_status"] == "approved"
        assert word["level_reviewed"] == 1 and word["level_source"] == "manual" and word["source"] == "test"
    assert client.get("/admin?q=катлаулысынау").status_code == 200
    assert client.post("/admin/lexicon", data={**data, "simple_word_id": str(bad_id)}).status_code == 422
    assert client.post("/admin/lexicon", data={**data, "level": "A1"}).status_code == 422
