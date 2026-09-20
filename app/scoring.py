"""Independent learning axes and the controls used by the reader."""

from __future__ import annotations

import time
from typing import Any

AXES = ("concrete", "gist", "grammar")
ALPHA = 0.3
# Help requests (translate, parse, simplify, comment) on one page before its hints get simpler.
HELP_THRESHOLD = 3
LEVEL_STEP = 0.15


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def knobs(state: dict[str, Any], comment: str = "") -> dict[str, Any]:
    help_count = int(state.get("page_help") or 0)
    # A page that needed help three times is read one level down: more glosses, stricter simplification.
    level = clamp(float(state.get("level") or 2.0) - (1.0 if help_count >= HELP_THRESHOLD else 0.0), 1.0, 6.0)
    weights = {
        name: clamp(1.0 - float(state.get(f"rate_{axis}", 0.5)), 0.0, 1.0)
        for name, axis in zip(("w_lex", "w_syn", "w_morph"), AXES)
    }
    if comment.strip():
        weights["w_lex"] *= 0.5
    return {
        **weights,
        "level": level,
        # Below B1 the axis weight may not lift the bar above A2: an A1 reader who keeps every
        # B1 word never sees a simplification, which is exactly what the level is for.
        "lexical_threshold": min(level + round(2 * (1 - weights["w_lex"])), 2.0) if level < 3 else level + round(2 * (1 - weights["w_lex"])),
        "max_sentence_words": 18 - round(8 * weights["w_syn"]),
        "morph_hint_fraction": 0.25 * weights["w_morph"],
        "mode": "targeted" if comment.strip() else "auto",
        "page_help": help_count,
    }


def _advance(state: dict[str, Any], axis: str, correct: bool, *, count_attempt: bool = True) -> dict[str, Any]:
    state = dict(state)
    name = f"rate_{axis}"
    old = float(state.get(name, 0.5))
    state[name] = clamp(old + ALPHA * (float(bool(correct)) - old), 0.0, 1.0)
    counter = f"attempts_{axis}"
    state[counter] = int(state.get(counter, 0)) + (1 if count_attempt else 0)
    # A correct answer never lowers the level; the band (rounded level) moves after ~4 answers one way.
    state["level"] = clamp(float(state.get("level") or 2.0) + LEVEL_STEP * (1.0 if correct else -1.0), 1.0, 6.0)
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


def register_struggle(conn: Any, session_id: int) -> None:
    """Reaching the help threshold on a page counts as a missed vocabulary check, not as an answer."""
    row = conn.execute("SELECT * FROM reading_sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        return
    session = _advance(dict(row), "concrete", False, count_attempt=False)
    conn.execute("UPDATE reading_sessions SET rate_concrete = ?, level = ? WHERE id = ?",
                 (session["rate_concrete"], session["level"], session_id))
    if not session["isolated"]:
        global_row = conn.execute("SELECT * FROM user_state WHERE user_id = ?", (session["user_id"],)).fetchone()
        if global_row is not None:
            global_state = _advance(dict(global_row), "concrete", False, count_attempt=False)
            conn.execute("UPDATE user_state SET rate_concrete = ?, level = ?, updated_at = ? WHERE user_id = ?",
                         (global_state["rate_concrete"], global_state["level"], int(time.time()), session["user_id"]))
