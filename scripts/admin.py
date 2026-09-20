#!/usr/bin/env python3
"""Mark texts with a genre and the 18+ rating from the command line; there is no web admin."""
import argparse
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.account_schema import GENRES
from app.db import get_db, init_db

RATINGS = ("unreviewed", "safe", "mature")


def lexicon_command(parser, args) -> int:
    """Only `approved` links reach the model, so a reviewer has to walk this queue somewhere."""
    with get_db() as conn:
        if args.action == "candidates":
            rows = conn.execute("""SELECT l.lemma,l.pos,l.level,l.mapping_relation,s.lemma AS simple,s.level AS simple_level
                                   FROM lexicon l JOIN simple_words s ON s.id=l.simple_word_id
                                   WHERE l.mapping_status='candidate' ORDER BY l.level DESC,l.lemma LIMIT ?""", (args.limit,)).fetchall()
            for row in rows:
                print(f"{row['lemma']:<18}{row['pos']:<8}{row['level']} → {row['simple']:<14}{row['simple_level']}  ({row['mapping_relation']})")
            queued = conn.execute("SELECT COUNT(*) FROM lexicon WHERE mapping_status='candidate'").fetchone()[0]
            print(f"кандидатов в очереди: {queued}")
            return 0
        if not args.lemma or not args.pos:
            parser.error("Укажите лемму и часть речи: scripts/admin.py lexicon approve <лемма> <pos>")
        if args.action == "approve":
            changed = conn.execute("""UPDATE lexicon SET mapping_status='approved',level_reviewed=1,level_source='manual',updated_at=?
                                      WHERE lemma=? AND pos=? AND simple_word_id IS NOT NULL""",
                                   (int(time.time()), args.lemma, args.pos)).rowcount
        else:
            changed = conn.execute("""UPDATE lexicon SET mapping_status='none',simple_word_id=NULL,updated_at=?
                                      WHERE lemma=? AND pos=?""", (int(time.time()), args.lemma, args.pos)).rowcount
            conn.execute("DELETE FROM simplify WHERE hard_lemma=? AND pos=? AND verified=0", (args.lemma, args.pos))
        if not changed:
            parser.error(f"Связь для {args.lemma}/{args.pos} не найдена.")
        conn.execute("INSERT INTO admin_events(actor_id,action,subject,created_at) VALUES(NULL,'cli_lexicon_mapping',?,?)",
                     (f"{args.lemma}/{args.pos}: {args.action}", int(time.time())))
    print(f"{args.lemma}/{args.pos}: {'подтверждена' if args.action == 'approve' else 'снята'}. Изменение действует сразу.")
    return 0


def document_command(parser, args) -> int:
    with get_db() as conn:
        if args.command == "list":
            for row in conn.execute("SELECT id,title,is_demo,genre,content_rating,page_count FROM documents ORDER BY id"):
                if row["is_demo"] and not args.all:
                    continue
                print(f"{row['id']:>4}  {row['content_rating']:<10} {row['genre']:<10} {row['page_count']:>3} стр.  {row['title']}")
            return 0
        if not conn.execute("SELECT 1 FROM documents WHERE id=?", (args.doc_id,)).fetchone():
            parser.error(f"Текст {args.doc_id} не найден.")
        if args.command == "mark":
            column, value, action = "content_rating", args.rating, "cli_document_moderation"
        else:
            column, value, action = "genre", args.genre, "cli_document_genre"
        conn.execute(f"UPDATE documents SET {column}=? WHERE id=?", (value, args.doc_id))
        conn.execute("INSERT INTO admin_events(actor_id,action,subject,created_at) VALUES(NULL,?,?,?)",
                     (action, f"{args.doc_id}: {value}", int(time.time())))
    print(f"Текст {args.doc_id}: {column}={value}. Изменение действует сразу.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Модерация KITAPBU: отметки текстов и связи «сложное → простое»")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="показать тексты, их жанр и отметку")
    listing.add_argument("--all", action="store_true", help="включая демо-истории")
    mark = commands.add_parser("mark", help="поставить возрастную отметку тексту")
    mark.add_argument("doc_id", type=int)
    mark.add_argument("--rating", choices=RATINGS, required=True,
                      help="unreviewed — не проверен; safe — общий доступ; mature — только 18+")
    genre = commands.add_parser("genre", help="назначить тексту жанр")
    genre.add_argument("doc_id", type=int)
    genre.add_argument("genre", choices=tuple(GENRES), help="жанр из списка GENRES")
    lexicon = commands.add_parser("lexicon", help="связи «сложное → простое»: очередь кандидатов и их подтверждение")
    lexicon.add_argument("action", choices=("candidates", "approve", "reject"))
    lexicon.add_argument("lemma", nargs="?")
    lexicon.add_argument("pos", nargs="?")
    lexicon.add_argument("--limit", type=int, default=50)
    args = parser.parse_args()
    init_db()
    if args.command == "lexicon":
        return lexicon_command(parser, args)
    return document_command(parser, args)


if __name__ == "__main__":
    raise SystemExit(main())
