"""Independent learning axes and the controls used by the reader."""

from __future__ import annotations

import time
from typing import Any

AXES = ("concrete", "gist", "grammar")
ALPHA = 0.3


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def knobs(state: dict[str, Any], comment: str = "") -> dict[str, Any]:
    level = clamp(float(state.get("level") or 2.0), 1.0, 6.0)
    weights = {
        name: clamp(1.0 - float(state.get(f"rate_{axis}", 0.5)), 0.0, 1.0)
        for name, axis in zip(("w_lex", "w_syn", "w_morph"), AXES)
    }
    if comment.strip():
        weights["w_lex"] *= 0.5
    return {
        **weights,
        "level": level,
        "lexical_threshold": level + round(2 * (1 - weights["w_lex"])),
        "max_sentence_words": 18 - round(8 * weights["w_syn"]),
        "morph_hint_fraction": 0.25 * weights["w_morph"],
        "mode": "targeted" if comment.strip() else "auto",
    }


def _advance(state: dict[str, Any], axis: str, correct: bool) -> dict[str, Any]:
    state = dict(state)
    name = f"rate_{axis}"
    old = float(state.get(name, 0.5))
    state[name] = clamp(old + ALPHA * (float(bool(correct)) - old), 0.0, 1.0)
    counter = f"attempts_{axis}"
    state[counter] = int(state.get(counter, 0)) + 1
    mean_rate = sum(float(state.get(f"rate_{a}", 0.5)) for a in AXES) / 3
    state["level"] = clamp(float(state.get("level") or 2.0) + mean_rate - 0.6, 1.0, 6.0)
    return state


def update_answer(conn: Any, session_id: int, axis: str, correct: bool) -> dict[str, Any]:
    """Update inside the caller's answer transaction; never commit on our own."""
    if axis not in AXES:
        raise ValueError("Неизвестная ось самопроверки")
    row = conn.execute("SELECT * FROM reading_sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        raise ValueError("Сессия чтения не найдена")
    session = _advance(dict(row), axis, correct)
    conn.execute(
        f"UPDATE reading_sessions SET rate_{axis} = ?, attempts_{axis} = ?, level = ? WHERE id = ?",
        (session[f"rate_{axis}"], session[f"attempts_{axis}"], session["level"], session_id),
    )
    if not session["isolated"]:
        conn.execute("INSERT OR IGNORE INTO user_state (user_id) VALUES (?)", (session["user_id"],))
        global_row = conn.execute("SELECT * FROM user_state WHERE user_id = ?", (session["user_id"],)).fetchone()
        global_state = _advance(dict(global_row), axis, correct)
        conn.execute(
            f"UPDATE user_state SET rate_{axis} = ?, attempts_{axis} = ?, level = ?, updated_at = ? WHERE user_id = ?",
            (global_state[f"rate_{axis}"], global_state[f"attempts_{axis}"], global_state["level"], int(time.time()), session["user_id"]),
        )
    return session
