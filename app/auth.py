"""Signed HTTP-only sessions, CSRF protection and salted scrypt passwords."""
import hashlib
import hmac
import re
import secrets
import sqlite3
import time

from fastapi import HTTPException, Request
from app.db import get_db
from app.account_schema import apply_level, parse_audience, parse_birth_year, parse_level


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, salt, expected = encoded.split("$")
        if scheme != "scrypt":
            return False
        actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1)
        return hmac.compare_digest(actual.hex(), expected)
    except (ValueError, TypeError):
        return False


def csrf_token(request: Request) -> str:
    if "csrf" not in request.session:
        request.session["csrf"] = secrets.token_urlsafe(32)
    return request.session["csrf"]


def check_csrf(request: Request, token: str | None = None) -> None:
    token = token or request.headers.get("X-CSRF-Token", "")
    expected = request.session.get("csrf", "")
    if not expected or not hmac.compare_digest(str(token).encode(), str(expected).encode()):
        raise HTTPException(403, "Обновите страницу и повторите действие.")


def current_user(request: Request) -> dict | None:
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    with get_db() as conn:
        row = conn.execute("SELECT id,login,is_guest,created_at,is_admin,audience,placement_completed,birth_year FROM users WHERE id=?",
                           (user_id,)).fetchone()
    return dict(row) if row else None


def ensure_user(request: Request) -> dict:
    user = current_user(request)
    if user:
        return user
    now = int(time.time())
    with get_db() as conn:
        cursor = conn.execute("INSERT INTO users(login,pw_hash,created_at,is_guest) VALUES(?,?,?,1)",
                              ("guest_" + secrets.token_hex(12), "!", now))
        user_id = cursor.lastrowid
        conn.execute("INSERT INTO user_state(user_id,updated_at) VALUES(?,?)", (user_id, now))
    request.session["user_id"] = user_id
    csrf_token(request)
    return {"id": user_id, "login": "Гость", "is_guest": 1, "created_at": now,
            "is_admin": 0, "audience": "adults", "placement_completed": 0, "birth_year": None}


def register(request: Request, login: str, password: str, *, level: str | None = None,
             audience: str = "adults", placement_mode: str = "test", birth_year: str | None = None) -> dict:
    login = login.strip()
    if not re.fullmatch(r"[\w.@+-]{3,64}", login) or login.lower().startswith("guest_"):
        raise ValueError("Логин: от 3 до 64 букв, цифр или символов . @ + - _.")
    if not 8 <= len(password) <= 256:
        raise ValueError("Пароль должен содержать от 8 до 256 символов.")
    audience = parse_audience(audience)
    # Set once at registration; no route changes it afterwards, so the 18+ gate cannot be toggled.
    year = parse_birth_year(birth_year)
    if placement_mode not in {"manual", "test"}:
        raise ValueError("Укажите уровень или выберите короткий тест.")
    chosen_level = parse_level(level) if placement_mode == "manual" else None
    user = current_user(request)
    now = int(time.time())
    password_hash = hash_password(password)
    try:
        with get_db() as conn:
            if user and user["is_guest"]:
                user_id = user["id"]
                conn.execute("UPDATE users SET login=?,pw_hash=?,is_guest=0 WHERE id=?",
                             (login, password_hash, user_id))
            else:
                cursor = conn.execute("INSERT INTO users(login,pw_hash,created_at) VALUES(?,?,?)",
                                      (login, password_hash, now))
                user_id = cursor.lastrowid
                conn.execute("INSERT INTO user_state(user_id,updated_at) VALUES(?,?)", (user_id, now))
            conn.execute("UPDATE users SET audience=?,placement_completed=?,birth_year=? WHERE id=?",
                         (audience, int(chosen_level is not None), year, user_id))
            if chosen_level is not None:
                apply_level(conn, user_id, chosen_level, event="registration_level")
    except sqlite3.IntegrityError as exc:
        raise ValueError("Этот логин уже занят.") from exc
    request.session.clear()
    request.session["user_id"] = user_id
    csrf_token(request)
    return current_user(request)


def login_user(request: Request, login: str, password: str) -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM users WHERE login=? AND is_guest=0", (login.strip(),)).fetchone()
    if len(password) > 256 or not row or not verify_password(password, row["pw_hash"]):
        raise ValueError("Неверный логин или пароль.")
    request.session.clear()
    request.session["user_id"] = row["id"]
    csrf_token(request)
    return current_user(request)
