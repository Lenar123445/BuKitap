#!/usr/bin/env python3
"""Re-split already uploaded texts to the current PAGE_WORDS cap.

Dry run by default: prints what would change. `--apply` rewrites the pages, drops the per-page
caches (analysis, simplifications, generated questions with their answers, help events) and moves
every reader's bookmark to the new page that starts where the old one did. Demo stories are never
touched: their fixture questions are bound to their pages.

Stop the application first (`make stop`), then `make backup`, then `--apply`: renumbering pages under
a running server leaves an in-flight generation writing about a page that has meanwhile moved.
"""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import settings
from app.db import get_db
from app.ingest import split_page


def plan(conn, cap: int) -> list[dict]:
    changes = []
    for doc in conn.execute("SELECT id,title,page_count FROM documents WHERE is_demo=0 ORDER BY id"):
        old = [row["raw_text"] or "" for row in conn.execute(
            "SELECT raw_text FROM pages WHERE doc_id=? ORDER BY page_no", (doc["id"],))]
        new, starts = [], {}
        for number, text in enumerate(old, 1):
            starts[number] = len(new) + 1
            new.extend(split_page(text, cap))
        if new != old:
            changes.append({"doc_id": doc["id"], "title": doc["title"], "old": old, "new": new, "starts": starts})
    return changes


def apply(conn, change: dict) -> None:
    doc_id = change["doc_id"]
    conn.execute("DELETE FROM pages WHERE doc_id=?", (doc_id,))
    conn.executemany("INSERT INTO pages VALUES(?,?,?)", [(doc_id, n, text) for n, text in enumerate(change["new"], 1)])
    conn.execute("UPDATE documents SET page_count=? WHERE id=?", (len(change["new"]), doc_id))
    conn.execute("DELETE FROM page_analysis WHERE doc_id=?", (doc_id,))
    conn.execute("DELETE FROM adaptations WHERE doc_id=?", (doc_id,))
    # foreign_keys=ON: quiz_answers of these questions go with them.
    conn.execute("DELETE FROM quiz_questions WHERE doc_id=?", (doc_id,))
    conn.execute("DELETE FROM help_events WHERE session_id IN (SELECT id FROM reading_sessions WHERE doc_id=?)", (doc_id,))
    for session in conn.execute("SELECT id,last_page FROM reading_sessions WHERE doc_id=?", (doc_id,)).fetchall():
        moved = change["starts"].get(session["last_page"], 1)
        conn.execute("UPDATE reading_sessions SET last_page=? WHERE id=?", (min(moved, len(change["new"])), session["id"]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="rewrite the database; without it only report")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation that the application is stopped")
    parser.add_argument("--words", type=int, default=settings.page_words, help=f"words per page (PAGE_WORDS={settings.page_words})")
    args = parser.parse_args()
    if args.apply and not args.yes:
        try:
            answer = input("Приложение остановлено (make stop)? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "д"):
            print("Отменено. Остановите приложение и повторите, либо запустите с --yes.")
            return 1
    with get_db() as conn:
        changes = plan(conn, args.words)
        for change in changes:
            longest = max((len(text.split()) for text in change["new"]), default=0)
            print(f"{change['doc_id']:>4}  {len(change['old']):>3} -> {len(change['new']):>3} стр.  "
                  f"до {longest} слов  {change['title']}")
            if args.apply:
                apply(conn, change)
    if args.words < 1:
        print("PAGE_WORDS меньше 1 — деление страниц выключено, менять нечего.")
    elif not changes:
        print(f"Все страницы уже не длиннее {args.words} слов.")
    elif not args.apply:
        print(f"{len(changes)} текстов будут перенарезаны. Сначала make backup, затем --apply.")
    else:
        print(f"Перенарезано текстов: {len(changes)}. Вопросы и упрощения этих страниц сброшены, закладки перенесены.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
