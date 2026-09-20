import re
import time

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
                       "password": "test-password123", "placement_mode": "manual", "level": "A2",
                       "birth_year": "1995", **data},
                       follow_redirects=False)


def test_registration_applies_known_level_without_privilege_escalation(client):
    client.get("/read/1")
    response = register(client, level="B2", is_admin="1")
    assert response.status_code == 303 and response.headers["location"] == "/"
    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE login='account-reader'").fetchone()
        assert user["placement_completed"] == 1 and user["is_admin"] == 0
        assert user["birth_year"] == 1995
        assert conn.execute("SELECT level FROM user_state WHERE user_id=?", (user["id"],)).fetchone()[0] == 4
        assert conn.execute("SELECT level FROM reading_sessions WHERE user_id=?", (user["id"],)).fetchone()[0] == 4
    # There is no web admin any more; moderation is a CLI (scripts/admin.py).
    assert client.get("/admin").status_code == 404


def test_registration_birth_year_is_optional_but_must_be_plausible_when_given(client):
    for bad in ("abc", "1899", "2999"):
        response = register(client, birth_year=bad)
        assert response.status_code == 400 and "рождения" in response.text
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM users WHERE is_guest=0").fetchone()[0] == 0
    assert register(client, birth_year="").status_code == 303
    with get_db() as conn:
        assert conn.execute("SELECT birth_year FROM users WHERE is_guest=0").fetchone()[0] is None


def test_mature_texts_stay_hidden_from_minors_and_guests_and_the_year_cannot_change(client):
    with get_db() as conn:
        conn.execute("UPDATE documents SET content_rating='mature' WHERE id=1")
        title = conn.execute("SELECT title FROM documents WHERE id=1").fetchone()[0]
    assert client.get("/read/1").status_code == 404
    assert title not in client.get("/").text
    register(client, birth_year=str(time.gmtime().tm_year - 15))
    assert client.get("/read/1").status_code == 404
    assert title not in client.get("/").text
    csrf = token(client, "/profile")
    for url in ("/profile/level", "/profile/genres"):
        client.post(url, data={"csrf_token": csrf, "level": "B1", "genres": "nature", "birth_year": "1980"})
    refused = client.post("/profile/birth-year", data={"csrf_token": csrf, "birth_year": "1980"})
    assert refused.status_code == 400 and "уже указан" in refused.text
    with get_db() as conn:
        assert conn.execute("SELECT birth_year FROM users WHERE is_guest=0").fetchone()[0] == time.gmtime().tm_year - 15
        conn.execute("UPDATE users SET birth_year=1980 WHERE is_guest=0")
    assert client.get("/read/1").status_code == 200
    assert title in client.get("/").text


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


def test_profile_genres_persist_in_order_and_an_invalid_genre_is_rejected(client):
    register(client)
    csrf = token(client, "/profile")
    response = client.post("/profile/genres", data={"csrf_token": csrf, "genres": ["nature", "poetry", "nature"]})
    assert response.status_code == 200 and "Любимые жанры сохранены" in response.text
    with get_db() as conn:
        assert conn.execute("SELECT genres FROM users").fetchone()[0] == "nature,poetry"
    profile = client.get("/profile").text
    assert 'value="nature" checked' in profile and 'value="poetry" checked' in profile and 'value="story" checked' not in profile
    assert client.post("/profile/genres", data={"csrf_token": csrf, "genres": ["nature", "admin"]}).status_code == 422
    assert client.post("/profile/genres", data={"csrf_token": csrf}).status_code == 200
    with get_db() as conn:
        assert conn.execute("SELECT genres FROM users").fetchone()[0] == ""


def test_library_filters_by_genre_and_lists_preferred_genres_first(client):
    with get_db() as conn:
        genres = dict(conn.execute("SELECT title,genre FROM documents WHERE is_demo=1"))
    assert genres == {"Китап белән бер көн": "everyday", "Урман сукмагы": "nature",
                      "Әбинең бакчасы": "everyday"}
    nature_only = client.get("/?genre=nature").text
    assert "Урман сукмагы" in nature_only and "Китап белән бер көн" not in nature_only
    everyone = client.get("/?genre=bogus").text
    assert all(title in everyone for title in genres)
    assert everyone.index("Китап белән бер көн") < everyone.index("Урман сукмагы")
    register(client)
    csrf = token(client, "/profile")
    client.post("/profile/genres", data={"csrf_token": csrf, "genres": "nature"})
    preferred = client.get("/").text
    order = [preferred.index(title) for title in ("Урман сукмагы", "Китап белән бер көн", "Әбинең бакчасы")]
    assert order == sorted(order)
    filtered = client.get("/?genre=everyday").text
    assert "Урман сукмагы" not in filtered and "Әбинең бакчасы" in filtered


def test_upload_stores_the_chosen_genre_and_falls_back_to_story(client):
    register(client)
    headers = {"X-CSRF-Token": token(client)}
    poem = client.post("/api/documents", headers=headers, data={"title": "Шигырь", "text": "Кояш чыга.", "genre": "poetry"})
    prose = client.post("/api/documents", headers=headers, data={"title": "Хикәя", "text": "Көн матур.", "genre": "bogus"})
    assert poem.status_code == 200 and prose.status_code == 200
    with get_db() as conn:
        stored = dict(conn.execute("SELECT title,genre FROM documents WHERE is_demo=0"))
    assert stored == {"Шигырь": "poetry", "Хикәя": "story"}
    shelf = client.get("/?genre=poetry").text
    assert "Шигырь" in shelf and "Хикәя" not in shelf


def test_profile_birth_year_is_set_once_and_keeps_minors_out_of_mature_texts(client):
    with get_db() as conn:
        conn.execute("UPDATE documents SET content_rating='mature' WHERE id=1")
    csrf = token(client, "/profile")
    assert client.post("/profile/birth-year", data={"csrf_token": csrf, "birth_year": "1980"}).status_code == 403
    register(client, birth_year="")
    csrf = token(client, "/profile")
    assert client.get("/read/1").status_code == 404
    assert client.post("/profile/birth-year", data={"csrf_token": csrf, "birth_year": "abc"}).status_code == 422
    minor = str(time.gmtime().tm_year - 15)
    saved = client.post("/profile/birth-year", data={"csrf_token": csrf, "birth_year": minor})
    assert saved.status_code == 200 and "Год рождения сохранён" in saved.text and 'name="birth_year"' not in saved.text
    assert client.get("/read/1").status_code == 404
    refused = client.post("/profile/birth-year", data={"csrf_token": csrf, "birth_year": "1980"})
    assert refused.status_code == 400 and "уже указан" in refused.text
    with get_db() as conn:
        assert conn.execute("SELECT birth_year FROM users WHERE is_guest=0").fetchone()[0] == int(minor)


def test_an_adult_year_set_in_profile_opens_mature_texts(client):
    with get_db() as conn:
        conn.execute("UPDATE documents SET content_rating='mature' WHERE id=1")
        title = conn.execute("SELECT title FROM documents WHERE id=1").fetchone()[0]
    register(client, birth_year="")
    assert title not in client.get("/").text
    csrf = token(client, "/profile")
    assert client.post("/profile/birth-year", data={"csrf_token": csrf, "birth_year": "1980"}).status_code == 200
    assert client.get("/read/1").status_code == 200
    assert title in client.get("/").text


def test_moderation_cli_sets_rating_and_genre_and_refuses_unknown_values(client, tmp_path, monkeypatch):
    import subprocess
    import sys
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / "scripts" / "admin.py"
    env = {"DB_PATH": str(settings.db_path), "LLM_PROVIDER": "mock", "EMBEDDINGS_ENABLED": "false",
           "AI_TOKEN_ACTIVE": "false", "AI_API_TOKEN": "", "SECRET_KEY": "test", "PATH": "/usr/bin:/bin"}
    ok = subprocess.run([sys.executable, str(script), "mark", "1", "--rating", "mature"], env=env, capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    with get_db() as conn:
        assert conn.execute("SELECT content_rating FROM documents WHERE id=1").fetchone()[0] == "mature"
        assert conn.execute("SELECT COUNT(*) FROM admin_events WHERE action='cli_document_moderation'").fetchone()[0] == 1
    genre = subprocess.run([sys.executable, str(script), "genre", "1", "poetry"], env=env, capture_output=True, text=True)
    assert genre.returncode == 0, genre.stderr
    with get_db() as conn:
        assert conn.execute("SELECT genre FROM documents WHERE id=1").fetchone()[0] == "poetry"
        assert conn.execute("SELECT COUNT(*) FROM admin_events WHERE action='cli_document_genre'").fetchone()[0] == 1
    bad = subprocess.run([sys.executable, str(script), "genre", "1", "bogus"], env=env, capture_output=True, text=True)
    assert bad.returncode != 0 and "invalid choice" in bad.stderr
    missing = subprocess.run([sys.executable, str(script), "mark", "999", "--rating", "safe"], env=env, capture_output=True, text=True)
    assert missing.returncode != 0 and "не найден" in missing.stderr
    listing = subprocess.run([sys.executable, str(script), "list", "--all"], env=env, capture_output=True, text=True)
    assert listing.returncode == 0 and "mature" in listing.stdout and "poetry" in listing.stdout
    # The reviewer's queue: only approved links reach the model, so candidates need a way to be approved.
    with get_db() as conn:
        simple_id = conn.execute("INSERT INTO simple_words(lemma,pos,level) VALUES('гади','adj',1)").lastrowid
        conn.execute("INSERT INTO lexicon(lemma,pos,level,simple_word_id,mapping_status) VALUES('катлаулы','adj',5,?,'candidate')", (simple_id,))
    queue = subprocess.run([sys.executable, str(script), "lexicon", "candidates"], env=env, capture_output=True, text=True)
    assert queue.returncode == 0 and "катлаулы" in queue.stdout
    assert subprocess.run([sys.executable, str(script), "lexicon", "approve", "катлаулы", "adj"], env=env, capture_output=True, text=True).returncode == 0
    with get_db() as conn:
        row = conn.execute("SELECT mapping_status,level_reviewed FROM lexicon WHERE lemma='катлаулы'").fetchone()
        assert tuple(row) == ("approved", 1)
    assert subprocess.run([sys.executable, str(script), "lexicon", "approve", "нет", "adj"], env=env, capture_output=True, text=True).returncode != 0
